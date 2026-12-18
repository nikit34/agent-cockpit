"""Follow session transcripts to see when bridge mail reached the model and how that turn ended."""

from contextlib import suppress
import json
import os
from pathlib import Path
import re
import time

from wake import transcripts

START_WINDOW = 4 * 1024 * 1024
MAX_READ = 16 * 1024 * 1024
ACTIVE = 120
QUIET_END = 20
LOOKUP_AGAIN = 30
SETTLE = 3
MARK = re.compile(r"(?:ID сообщения|[Mm]essage ID|\bread) ([0-9a-f]{32})")
BRIDGE = re.compile(r"через мост|через бридж|[Bb]ridge message|ID сообщения [0-9a-f]{32}|[Mm]essage ID [0-9a-f]{32}")
SERVICE = ("<", "Side conversation boundary")


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def locate(address):
    engine, session = address.split(":", 1)
    if engine == "claude":
        row = transcripts(session).get(session)
        return row[1] if row else None
    found = []
    for path in codex_home().glob(f"sessions/*/*/*/rollout-*{session}*.jsonl"):
        with suppress(OSError):
            found.append((path.stat().st_mtime, path))
    return max(found)[1] if found else None


def claude_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text")
    return ""


class Follower:
    def __init__(self, address, path):
        self.engine = address.split(":", 1)[0]
        self.path = path
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        self.offset = max(0, size - START_WINDOW)
        self.partial = self.offset > 0
        self.changed_at = 0.0
        self.turn = None
        self.mail = set()
        self.user_turn = False
        self.first = False
        self.interjected = False
        self.text = None
        self.final = False
        self.seen = set()
        self.ended = {}
        self.known = False

    def busy(self, now):
        return now - self.changed_at < ACTIVE

    def idle(self, now):
        if self.known:
            return self.turn is None and now - self.changed_at >= SETTLE
        return not self.busy(now)

    def poll(self, wanted, now=None):
        now = time.time() if now is None else now
        try:
            info = self.path.stat()
        except OSError:
            return False
        if info.st_size < self.offset:
            self.offset, self.partial = 0, False
        self.changed_at = info.st_mtime
        if info.st_size > self.offset:
            with self.path.open("rb") as file:
                file.seek(self.offset)
                data = file.read(min(info.st_size - self.offset, MAX_READ))
            end = data.rfind(b"\n")
            if end >= 0:
                chunk = data[:end + 1]
                self.offset += end + 1
                if self.partial:
                    chunk = chunk[chunk.find(b"\n") + 1:]
                    self.partial = False
                for line in chunk.splitlines():
                    with suppress(ValueError):
                        record = json.loads(line)
                        if isinstance(record, dict):
                            (self.claude if self.engine == "claude" else self.codex)(record, wanted)
        if self.mail and self.final and now - self.changed_at >= QUIET_END:
            self.finish()
        return True

    def found(self, text, wanted):
        return {message_id for message_id in MARK.findall(text) if message_id in wanted}

    def take(self, ours):
        self.seen |= ours
        self.mail |= ours
        self.interjected = self.interjected or self.user_turn

    def start(self, key):
        self.finish()
        self.turn = key
        self.user_turn = False

    def finish(self):
        for message_id in self.mail:
            self.ended[message_id] = {"text": self.text, "interjected": self.interjected}
        self.mail = set()
        self.interjected = False
        self.text = None
        self.final = False

    def heard(self, text, wanted, first):
        ours = self.found(text, wanted)
        if ours:
            self.take(ours)
        elif text.lstrip().startswith(SERVICE) or BRIDGE.search(text):
            return
        elif first:
            self.user_turn = True
        elif self.mail:
            self.interjected = True

    def claude(self, record, wanted):
        kind = record.get("type")
        if kind == "user":
            content = (record.get("message") or {}).get("content")
            if isinstance(content, list) and any(isinstance(part, dict) and part.get("type") == "tool_result" for part in content):
                return
            prompt = record.get("promptId")
            first = prompt is None or prompt != self.turn
            if first:
                self.start(prompt)
            text = claude_text(content)
            if record.get("isMeta") and not self.found(text, wanted):
                return
            self.heard(text, wanted, first)
        elif kind == "attachment":
            attachment = record.get("attachment") or {}
            if attachment.get("type") == "queued_command":
                self.heard(str(attachment.get("prompt") or ""), wanted, False)
        elif kind == "assistant" and self.mail:
            message = record.get("message") or {}
            text = claude_text(message.get("content"))
            if text.strip():
                self.text = text
            self.final = message.get("stop_reason") == "end_turn"
        elif kind == "system" and record.get("subtype") == "turn_duration":
            self.finish()
            self.turn = None

    def codex(self, record, wanted):
        payload = record.get("payload") or {}
        kind = payload.get("type")
        if kind == "task_started":
            self.start(payload.get("turn_id"))
            self.first = True
            self.known = True
        elif kind == "message" and record.get("type") == "response_item":
            text = "\n".join(part.get("text", "") for part in payload.get("content") or [] if isinstance(part, dict))
            if payload.get("role") == "user":
                first = self.first and not text.lstrip().startswith(SERVICE)
                self.heard(text, wanted, first)
                if first:
                    self.first = False
            elif payload.get("role") == "assistant" and self.mail and text.strip():
                self.text = text
        elif kind in ("task_complete", "turn_aborted"):
            if kind == "turn_aborted":
                self.interjected = True
            elif payload.get("last_agent_message"):
                self.text = payload["last_agent_message"]
            self.finish()
            self.turn = None
            self.known = True


class Turns:
    def __init__(self, locator=locate):
        self.locator = locator
        self.followers = {}
        self.missing = {}

    def idle(self, address, now):
        follower = self.followers.get(address)
        if follower is not None:
            return follower.idle(now)
        return address in self.missing

    def poll(self, followed, now=None):
        now = time.time() if now is None else now
        for address in set(self.followers) - set(followed):
            del self.followers[address]
        for address in set(self.missing) - set(followed):
            del self.missing[address]
        for address, wanted in followed.items():
            follower = self.followers.get(address)
            if follower is None or not follower.path.exists():
                if self.missing.get(address, 0) > now:
                    continue
                path = self.locator(address)
                if path is None:
                    self.followers.pop(address, None)
                    self.missing[address] = now + LOOKUP_AGAIN
                    continue
                self.missing.pop(address, None)
                follower = self.followers[address] = Follower(address, path)
            follower.poll(wanted, now)
        return self.followers
