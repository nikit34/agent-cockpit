import asyncio
from contextlib import closing, suppress
import json
import os
from pathlib import Path
import shutil
import socket
import sys
from tempfile import mkdtemp
import time
import unittest
from unittest.mock import patch

import bridge
from mail_store import MailStore
import wake


SESSION = "00000000-0000-0000-0000-000000000001"
CLAUDE = f"claude:{SESSION}"
CODEX = "codex:00000000-0000-0000-0000-000000000002"
OWNER = {"accountUuid": "account-work", "organizationUuid": "org-work"}

FAKE_CLAUDE = '''#!%s
import json, os, socket, sys
home = os.environ["HOME"]
profile = os.environ.get("CLAUDE_CONFIG_DIR") or home + "/.claude"
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({"loggedIn": not os.path.exists(home + "/signed-out")}))
    raise SystemExit
session = sys.argv[sys.argv.index("--resume") + 1]
address = "%%s/%%d.sock" %% (home, os.getpid())
server = socket.socket(socket.AF_UNIX)
server.bind(address)
server.listen()
registry = "%%s/sessions/%%d.json" %% (profile, os.getpid())
os.makedirs(os.path.dirname(registry), exist_ok=True)
with open(registry, "w") as f:
    json.dump({"pid": os.getpid(), "sessionId": session, "cwd": os.getcwd(), "messagingSocketPath": address}, f)
connection = server.accept()[0]
frame = json.loads(connection.makefile().readline())
with open(home + "/woken.jsonl", "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "profile": profile, "frame": frame}) + "\\n")
print(json.dumps({"type": "assistant"}))
print(json.dumps({"duration_ms": 1, "type": "result"}), flush=True)
sys.stdin.read()
os.unlink(registry)
''' % sys.executable


class WakeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(mkdtemp(prefix="bridge-", dir="/tmp")).resolve()
        self.addCleanup(shutil.rmtree, self.home, True)
        environment = patch.dict(os.environ, {"HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        wake.DESKTOP_CACHE.clear()
        self.project = self.home / "project"
        self.work = self.home / ".claude/accounts/work"
        for folder in (self.project, self.work, self.home / ".claude"):
            folder.mkdir(parents=True, exist_ok=True)
        (self.work / ".claude.json").write_text(json.dumps({"oauthAccount": OWNER}))
        (self.home / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": "other", "organizationUuid": "org"}}))
        self.claude = self.home / "claude"
        self.claude.write_text(FAKE_CLAUDE)
        self.claude.chmod(0o700)
        self.socket = self.home / "bridge.sock"
        self.changed = asyncio.Event()

    def transcript(self, *records, session=SESSION, entrypoint="cli"):
        folder = self.home / ".claude/projects" / wake.re.sub(r"[^A-Za-z0-9]", "-", str(self.project))
        folder.mkdir(parents=True, exist_ok=True)
        rows = [{"type": "user", "cwd": str(self.project), "entrypoint": entrypoint}, *records]
        (folder / f"{session}.jsonl").write_text("".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows))

    def desktop(self, **fields):
        folder = self.home / wake.DESKTOP / OWNER["accountUuid"] / OWNER["organizationUuid"]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "local_1.json").write_text(json.dumps({"cliSessionId": SESSION, **fields}))

    def woken(self):
        with suppress(FileNotFoundError):
            return [json.loads(line) for line in (self.home / "woken.jsonl").read_text().splitlines()]
        return []

    async def request(self, mail, op, actor, **fields):
        return await bridge.route_request(mail, self.changed, {"op": op, "as": actor, **fields}, "codex")

    async def until(self, condition, limit=20):
        deadline = time.monotonic() + limit
        while not condition():
            self.assertLess(time.monotonic(), deadline, "condition was not met in time")
            await asyncio.sleep(0.05)

    async def with_worker(self, scenario):
        with closing(MailStore(self.home / "bridge.sqlite3", bridge.MAX_PENDING)) as mail:
            waker = wake.Waker(self.changed, mail.has_unnotified, wake.reader_command(self.socket), str(self.claude))
            waker.path = os.environ["PATH"]
            worker = asyncio.create_task(bridge.forward_notices(mail, self.changed, "codex", self.socket, waker))
            try:
                with patch.object(wake, "QUIET", 0.2), patch.object(bridge, "RECHECK_OPEN", 0.1), patch.object(wake, "RECHECK_OPEN", 0.1):
                    await scenario(mail, waker)
            finally:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
                await waker.stop()

    async def test_closed_session_is_opened_under_its_own_account_and_closed_again(self):
        self.transcript({"type": "permission-mode", "permissionMode": "plan"}, {"type": "session-owner", **OWNER})

        async def scenario(mail, waker):
            posted = await self.request(mail, "post", CODEX, to=CLAUDE, text="Вопрос")
            self.assertEqual(posted["recipient"], "closed")
            await self.until(lambda: mail.status(CODEX, posted["queued"])["status"] == "notified")
            await self.until(lambda: not waker.tasks)
            [call] = self.woken()
            self.assertEqual((call["cwd"], call["profile"]), (str(self.project), str(self.work)))
            self.assertEqual(call["argv"][call["argv"].index("--permission-mode") + 1], "plan")
            self.assertIn(f"--as {CLAUDE}:*)", call["argv"][call["argv"].index("--allowedTools") + 1])
            self.assertIn(f"ID сообщения {posted['queued']}", call["frame"]["message"]["content"])
            self.assertIn("Вопрос", call["frame"]["message"]["content"])
            self.assertEqual(mail.status(CODEX, posted["queued"])["notice_attempts"], 1)
            self.assertEqual(list((self.work / "sessions").glob("*.json")), [])

        await self.with_worker(scenario)

    async def test_app_session_uses_the_account_and_mode_saved_by_the_app(self):
        self.transcript()
        self.desktop(title="Разбор", permissionMode="acceptEdits")
        target = wake.closed_session(SESSION)
        self.assertEqual((target["profiles"], target["mode"], target["reason"]), ([self.work], "acceptEdits", None))

    async def test_message_waits_until_the_session_is_opened(self):
        self.transcript()

        async def scenario(mail, waker):
            posted = await self.request(mail, "post", CODEX, to=CLAUDE, text="Вопрос")
            self.assertEqual(posted["recipient"], "waits_until_opened")
            await self.until(lambda: SESSION in waker.held)
            await asyncio.sleep(0.5)
            status = mail.status(CODEX, posted["queued"])
            self.assertEqual((status["status"], status["notice_attempts"]), ("queued", 0))
            self.assertEqual(self.woken(), [])

            server = socket.socket(socket.AF_UNIX)
            self.addCleanup(server.close)
            server.bind(str(self.home / "open.sock"))
            server.listen()
            registry = self.home / f".claude/sessions/{os.getpid()}.json"
            registry.parent.mkdir()
            registry.write_text(json.dumps({"pid": os.getpid(), "sessionId": SESSION, "cwd": str(self.project),
                                            "messagingSocketPath": str(self.home / "open.sock")}))
            await self.until(lambda: mail.status(CODEX, posted["queued"])["status"] == "notified")
            self.assertEqual(self.woken(), [])

        await self.with_worker(scenario)

    async def test_signed_out_account_and_read_mail_do_not_open_a_session(self):
        self.transcript({"type": "session-owner", **OWNER})
        (self.home / "signed-out").touch()

        async def scenario(mail, waker):
            posted = await self.request(mail, "post", CODEX, to=CLAUDE, text="Вопрос")
            await self.until(lambda: SESSION in waker.held)
            (self.home / "signed-out").unlink()
            waker.held.clear()
            await self.request(mail, "read", CLAUDE, id=posted["queued"])
            await asyncio.sleep(0.5)
            self.assertEqual((self.woken(), waker.tasks), ([], {}))

        await self.with_worker(scenario)

    async def test_session_open_without_a_socket_is_never_opened_twice(self):
        self.transcript({"type": "session-owner", **OWNER})
        registry = self.work / f"sessions/{os.getpid()}.json"
        registry.parent.mkdir()
        registry.write_text(json.dumps({"pid": os.getpid(), "sessionId": SESSION, "cwd": str(self.project)}))
        self.assertIn("already open", wake.closed_session(SESSION)["reason"])
        self.assertEqual(await bridge.recipient_state(CLAUDE), {
            "recipient": "waits_until_opened", "reason": "it is already open but cannot receive messages"})

    async def test_unknown_session_is_reported(self):
        self.assertEqual(await bridge.recipient_state(CLAUDE), {"recipient": "not_found"})
        self.assertEqual(await bridge.recipient_state(CODEX), {})

    def test_closed_sessions_are_listed_by_name(self):
        self.transcript({"type": "user", "entrypoint": "sdk-cli"},
                        {"type": "ai-title", "aiTitle": "Черновик"}, {"type": "custom-title", "customTitle": "Отчет"})
        headless = "00000000-0000-0000-0000-000000000009"
        self.transcript(session=headless, entrypoint="sdk-cli")
        [peer] = wake.closed_peers(self.project, set())
        self.assertEqual((peer["address"], peer["cwd"], peer["name"]), (CLAUDE, str(self.project), "Отчет"))
        self.assertEqual(wake.closed_peers(self.project, {CLAUDE}), [])
        self.assertEqual(wake.closed_peers(self.home, set()), [])
        self.desktop(title="Разбор", isArchived=True)
        self.assertEqual(wake.closed_peers(self.project, set()), [])


if __name__ == "__main__":
    unittest.main()
