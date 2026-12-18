import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import shlex
import sqlite3
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import bridge
from mail_store import BridgeError, MailStore, utc_timestamp
import session_routes


CLAUDE = "claude:00000000-0000-0000-0000-000000000001"
CODEX = "codex:00000000-0000-0000-0000-000000000002"
OTHER = "codex:00000000-0000-0000-0000-000000000003"


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "bridge.sqlite3"
        self.socket = Path(temporary.name) / "bridge with spaces.sock"
        self.changed = asyncio.Event()

    async def request(self, mail, op, actor, **fields):
        return await bridge.route_request(mail, self.changed, {"op": op, "as": actor, **fields}, "codex")

    async def notify(self, mail):
        # Stop the worker when it finishes this pass and waits for more mail.
        with patch.object(self.changed, "wait", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await bridge.forward_notices(mail, self.changed, "codex", self.socket)

    async def test_receipt_and_reply_do_not_start_work(self):
        body = "[Задание 9 · Мониторинг]\nПодготовь план."
        with closing(MailStore(self.database, bridge.MAX_PENDING)) as mail:
            posted = await self.request(mail, "post", CLAUDE, to=CODEX, text=body)
            task_id = posted["queued"]
            original = (await self.request(mail, "read", CODEX, id=task_id))["message"]
            self.assertEqual(original["task"]["state"], "pending")
            prompt = session_routes.notice(self.socket, original)
            self.assertIn(f"task {task_id} start", prompt)
            self.assertIn(body, prompt)
            reply = await self.request(mail, "reply", CODEX, id=task_id, text="Принял.")
            await self.request(mail, "ack", CLAUDE, id=reply["queued_reply"])
            status = await self.request(mail, "status", CLAUDE, id=task_id)
            self.assertEqual(status["status"], "acknowledged")
            self.assertEqual(status["task"]["state"], "pending")
            self.assertEqual((await self.request(mail, "tasks", CLAUDE))["tasks"][0]["state"], "pending")
            self.assertEqual((await self.request(mail, "tasks", OTHER))["tasks"], [])
            plain = await self.request(mail, "post", CLAUDE, to=CODEX, text=body, track_task=False)
            self.assertIsNone((await self.request(mail, "status", CODEX, id=plain["queued"]))["task"])

    async def test_delayed_notification_returns_a_receipt_without_reopening_the_message(self):
        with closing(MailStore(self.database, bridge.MAX_PENDING)) as mail:
            for sender, recipient in ((CLAUDE, CODEX), (CODEX, CLAUDE)):
                message_id = (await self.request(mail, "post", sender, to=recipient, text="Проверка"))["queued"]
                incoming = await self.request(mail, "read", recipient, id=message_id)
                self.assertEqual(incoming["status"], "available")
                for language in ("ru", "en"):
                    prompt = session_routes.notice(self.socket, incoming["message"], recipient_language=language)
                    self.assertIn("Проверка", prompt)
                    self.assertIn("второй раз его не выполняй" if language == "ru" else "do not act on it a second time", prompt)

                reply = await self.request(mail, "reply", recipient, id=message_id, text="Получено")
                self.assertEqual(await self.request(mail, "read", recipient, id=message_id),
                                 {"id": message_id, "status": "acknowledged", "message": None,
                                  "reply_id": reply["queued_reply"]})
                other = await self.request(mail, "read", OTHER, id=message_id)
                missing = await self.request(mail, "read", recipient, id="unknown")
                self.assertEqual(other, {"id": message_id, "status": "not_found", "message": None})
                self.assertEqual(missing, {"id": "unknown", "status": "not_found", "message": None})
                reply_id = reply["queued_reply"]
                await self.request(mail, "ack", sender, id=reply_id)
                self.assertEqual(await self.request(mail, "read", sender, id=reply_id),
                                 {"id": reply_id, "status": "acknowledged", "message": None})
            self.assertEqual(mail.pending_notices(time.time()), [])

    async def test_notification_is_cancelled_if_ack_arrives_during_claude_connect(self):
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        peers = [{"address": CLAUDE, "socket": "/tmp/mock-claude.sock"}]
        with closing(MailStore(self.database, bridge.MAX_PENDING)) as mail:
            message_id = (await self.request(mail, "post", CODEX, to=CLAUDE, text="Проверка"))["queued"]

            async def connect(_socket):
                await self.request(mail, "ack", CLAUDE, id=message_id)
                return None, writer

            with (patch.object(session_routes, "claude_sessions", return_value=peers),
                  patch.object(session_routes.asyncio, "open_unix_connection", side_effect=connect)):
                await self.notify(mail)
            writer.write.assert_not_called()
            writer.close.assert_called_once()
            writer.wait_closed.assert_awaited_once()
            self.assertEqual((await self.request(mail, "read", CLAUDE, id=message_id))["status"], "acknowledged")
            self.assertIsNone(mail.next_notice_at())

    async def test_task_updates_sync_after_restart_and_require_the_correct_actor(self):
        with closing(MailStore(self.database, bridge.MAX_PENDING)) as mail:
            task_id = (await self.request(mail, "post", CLAUDE, to=CODEX, text="Run checks", track_task=True))["queued"]
            await self.request(mail, "ack", CODEX, id=task_id)
            with self.assertRaisesRegex(BridgeError, "Only the task recipient"):
                await self.request(mail, "task", CLAUDE, id=task_id, action="start", text="First action")
            with self.assertRaisesRegex(BridgeError, "Cannot complete"):
                await self.request(mail, "task", CODEX, id=task_id, action="complete", text="Not actually done")
            blocked = await self.request(mail, "task", CODEX, id=task_id, action="block", text="Waiting for access")
            started = await self.request(mail, "task", CODEX, id=task_id, action="start", text="Started local check", if_revision=2)
            self.assertEqual(started, await self.request(
                mail, "task", CODEX, id=task_id, action="start", text="Started local check", if_revision=2
            ))
            with self.assertRaisesRegex(BridgeError, "Task revision is 3"):
                await self.request(mail, "task", CODEX, id=task_id, action="complete", text="Tests passed", if_revision=2)

        with closing(MailStore(self.database, bridge.MAX_PENDING)) as mail:
            deliver = AsyncMock(return_value=True)
            with patch.object(bridge, "deliver", deliver):
                await self.notify(mail)
            self.assertEqual(deliver.await_count, 2)
            update = (await self.request(mail, "read", CLAUDE, id=blocked["task"]["notice_id"]))["message"]
            self.assertEqual(update["task_update"]["state"], "blocked")
            self.assertEqual(update["task"]["state"], "in_progress")
            self.assertIn("revision 2", session_routes.notice(self.socket, update, recipient_language="en"))
            with self.assertRaisesRegex(BridgeError, "Acknowledge this task update"):
                await self.request(mail, "reply", CLAUDE, id=blocked["task"]["notice_id"], text="Got it")
            await self.request(mail, "ack", CLAUDE, id=blocked["task"]["notice_id"])
            await self.request(mail, "task", CODEX, id=task_id, action="complete", text="Tests passed", if_revision=3)
            with self.assertRaisesRegex(BridgeError, "Only the task sender"):
                await self.request(mail, "task", CODEX, id=task_id, action="confirm", text="Self-confirm")
            confirmed = await self.request(mail, "task", CLAUDE, id=task_id, action="confirm", text="Verified test output")
            for actor in (CLAUDE, CODEX):
                status = await self.request(mail, "status", actor, id=task_id)
                self.assertEqual(status["task"], confirmed["task"])
            self.assertEqual(confirmed["task"]["state"], "confirmed")
            reopened = await self.request(mail, "task", CLAUDE, id=task_id, action="reopen", text="New regression")
            self.assertEqual(reopened["task"]["state"], "pending")

    async def test_full_inbox_cannot_leave_an_update_without_a_notice(self):
        with closing(MailStore(self.database, 1)) as mail:
            task_id = (await self.request(mail, "post", CLAUDE, to=CODEX, text="[Task 7] Check queue"))["queued"]
            other = (await self.request(mail, "post", CODEX, to=CLAUDE, text="Other mail"))["queued"]
            with self.assertRaisesRegex(BridgeError, "Recipient inbox is full"):
                await self.request(mail, "task", CODEX, id=task_id, action="start", text="Started checks")
            self.assertEqual(mail.task_status(task_id)["state"], "pending")
            await self.request(mail, "ack", CLAUDE, id=other)
            started = await self.request(mail, "task", CODEX, id=task_id, action="start", text="Started checks")
            self.assertEqual(started["task"]["revision"], 2)

    async def test_round_trip_in_both_directions(self):
        process = Mock(returncode=0, wait=AsyncMock(return_value=0))
        queue = AsyncMock(return_value=process)
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        connect = AsyncMock(return_value=(None, writer))
        peers = [{"address": CLAUDE, "socket": "/tmp/mock-claude.sock"}]

        with (
            closing(MailStore(self.database, bridge.MAX_PENDING)) as mail,
            patch.object(session_routes.asyncio, "create_subprocess_exec", queue),
            patch.object(session_routes.asyncio, "open_unix_connection", connect),
            patch.object(session_routes, "claude_sessions", return_value=peers),
        ):
            self.assertEqual((await self.request(mail, "language", CLAUDE))["language"], "ru")
            self.assertEqual((await self.request(mail, "language", CODEX, language="en"))["language"], "en")
            with self.assertRaisesRegex(BridgeError, "Expected language"):
                await self.request(mail, "language", CODEX, language="unsupported")

            body = 'Проверь эту строку: `print("$HOME")`\nСпасибо!'
            to_codex = (await self.request(mail, "post", CLAUDE, to=CODEX, text=body))["queued"]
            to_claude = (await self.request(mail, "post", CODEX, to=CLAUDE, text=body))["queued"]
            status = await self.request(mail, "status", CLAUDE, id=to_codex)
            self.assertEqual(status["status"], "queued")
            self.assertIsNone(status["notified_at"])
            self.assertNotIn("text", status)
            with self.assertRaisesRegex(BridgeError, "Message not found"):
                await self.request(mail, "status", OTHER, id=to_codex)

            await self.notify(mail)
            argv = queue.call_args.args
            self.assertEqual(argv[:5], ("codex", "queue", "--thread", CODEX.split(":")[1], "--message"))
            self.assertIn(f"Bridge message from session Claude {CLAUDE}", argv[5])
            self.assertIn("answer the sender in Russian", argv[5])
            self.assertIn(f"Message ID {to_codex}", argv[5])
            self.assertIn(f"reply {to_codex}`", argv[5])
            self.assertIn(body, argv[5])
            self.assertNotIn(" read ", argv[5])
            self.assertEqual(argv[5].count(f"'{self.socket}'"), 1)

            connect.assert_awaited_once_with(peers[0]["socket"])
            frame = json.loads(writer.write.call_args.args[0])
            self.assertEqual(frame["session_id"], CLAUDE.split(":")[1])
            self.assertIn("Сообщение", frame["message"]["content"])
            self.assertIn("на английском языке через", frame["message"]["content"])
            self.assertIn(f"ID сообщения {to_claude}", frame["message"]["content"])
            self.assertIn(f"reply {to_claude}`", frame["message"]["content"])
            self.assertIn(body, frame["message"]["content"])

            reply_ids = {}
            for message_id, sender, recipient, reply_body in (
                (to_codex, CLAUDE, CODEX, "Да, всё дошло."),
                (to_claude, CODEX, CLAUDE, "Yes, it arrived."),
            ):
                for actor in (sender, recipient):
                    status = await self.request(mail, "status", actor, id=message_id)
                    self.assertEqual(status["status"], "notified")
                    self.assertIsNotNone(status["notified_at"])
                message = (await self.request(mail, "read", recipient, id=message_id))["message"]
                self.assertEqual(message["text"], body)
                reply = await self.request(mail, "reply", recipient, id=message_id, text=reply_body)
                self.assertEqual(reply["acknowledged"], message_id)
                self.assertEqual(await self.request(mail, "reply", recipient, id=message_id, text="retry"), reply)
                status = await self.request(mail, "status", sender, id=message_id)
                self.assertEqual(status["status"], "acknowledged")
                reply_id = reply["queued_reply"]
                reply_ids[sender] = (reply_id, reply_body, message_id)

            await self.notify(mail)
            self.assertEqual(queue.await_count, 2)
            self.assertEqual(connect.await_count, 2)
            claude_prompt = json.loads(writer.write.call_args.args[0])["message"]["content"]
            for prompt, recipient, expected in (
                (claude_prompt, CLAUDE, "Перескажи его здесь на русском"),
                (queue.call_args.args[5], CODEX, "Report it here in English"),
            ):
                reply_id, reply_body, message_id = reply_ids[recipient]
                self.assertIn(expected, prompt)
                self.assertIn(reply_id, prompt)
                self.assertIn(reply_body, prompt)
                self.assertNotIn("`ack`", prompt)
                message = (await self.request(mail, "read", recipient, id=reply_id))["message"]
                self.assertEqual((message["text"], message["reply_to"]), (reply_body, message_id))
                await self.request(mail, "ack", recipient, id=reply_id)
                self.assertEqual((await self.request(mail, "status", recipient, id=reply_id))["status"], "acknowledged")

            await self.notify(mail)
            self.assertEqual(queue.await_count, 2)
            self.assertEqual(connect.await_count, 2)

    async def test_failed_notice_retries_after_restart(self):
        clock = Mock()
        clock.time.return_value = 100.0
        deliver = AsyncMock(side_effect=[OSError("unavailable"), True])
        with patch.object(bridge, "time", clock), patch.object(bridge, "deliver", deliver):
            with closing(MailStore(self.database, bridge.MAX_PENDING)) as mail:
                await self.request(mail, "language", CODEX, language="en")
                message_id = (await self.request(mail, "post", CLAUDE, to=CODEX, text="Привет!"))["queued"]
                await self.notify(mail)
                deliver.assert_awaited_once()
                self.assertEqual(mail.status(CLAUDE, message_id)["status"], "queued")

            with closing(MailStore(self.database, bridge.MAX_PENDING)) as mail:
                self.assertEqual(mail.session_language(CODEX), "en")
                self.assertEqual(mail.next_notice_at(), 130.0)
                await self.notify(mail)
                deliver.assert_awaited_once()

                clock.time.return_value = 130.0
                await self.notify(mail)
                self.assertEqual(deliver.await_count, 2)
                self.assertEqual(deliver.await_args.args[2]["id"], message_id)
                self.assertEqual(deliver.await_args.kwargs["recipient_language"], "en")
                self.assertEqual(deliver.await_args.kwargs["sender_language"], "ru")
                self.assertEqual(mail.next_notice_at(), 1030.0)

            with closing(MailStore(self.database, bridge.MAX_PENDING)) as mail:
                self.assertEqual(mail.status(CODEX, message_id)["status"], "notified")
                message = (await self.request(mail, "read", CODEX, id=message_id))["message"]
                self.assertEqual(message["text"], "Привет!")

    async def test_unacknowledged_notice_pauses_and_can_be_retried(self):
        clock = Mock()
        clock.time.return_value = 100.0
        deliver = AsyncMock(side_effect=[False, True, True, False, True, True])
        with patch.object(bridge, "time", clock), patch.object(bridge, "deliver", deliver):
            with closing(MailStore(self.database, bridge.MAX_PENDING)) as mail:
                message_id = (await self.request(mail, "post", CLAUDE, to=CODEX, text="Вопрос"))["queued"]
                for attempt_time in (100, 130, 1030, 1930, 2170):
                    clock.time.return_value = attempt_time
                    await self.notify(mail)
                self.assertEqual(deliver.await_count, 5)

            with closing(MailStore(self.database, bridge.MAX_PENDING)) as mail:
                clock.time.return_value = 10_000
                await self.notify(mail)
                self.assertEqual(deliver.await_count, 5)
                status = await self.request(mail, "status", CLAUDE, id=message_id)
                self.assertEqual(status["status"], "paused")
                self.assertEqual(status["notice_attempts"], 5)
                self.assertEqual(status["first_notified_at"], utc_timestamp(130))
                self.assertEqual(status["notified_at"], utc_timestamp(2170))
                self.assertEqual(status["last_attempt_at"], utc_timestamp(2170))
                self.assertIsNone(status["next_retry_at"])
                self.assertIsNone(mail.next_notice_at())
                with self.assertRaisesRegex(BridgeError, "Message not found"):
                    await self.request(mail, "retry", OTHER, id=message_id)
                self.assertEqual(await self.request(mail, "retry", CLAUDE, id=message_id),
                                 {"retry_scheduled": message_id})
                with self.assertRaisesRegex(BridgeError, "Only paused"):
                    await self.request(mail, "retry", CLAUDE, id=message_id)
                await self.notify(mail)
                status = await self.request(mail, "status", CLAUDE, id=message_id)
                self.assertEqual(deliver.await_count, 6)
                self.assertEqual(status["status"], "notified")
                self.assertEqual(status["notice_attempts"], 6)
                self.assertEqual(status["first_notified_at"], utc_timestamp(130))
                self.assertEqual(status["notified_at"], utc_timestamp(10_000))

    async def test_read_grace_period_survives_notification_completion(self):
        clock = Mock()
        clock.time.return_value = 100
        with closing(MailStore(self.database, bridge.MAX_PENDING)) as mail, patch.object(bridge, "time", clock):
            message_id = (await self.request(mail, "post", CODEX, to=CLAUDE, text="Вопрос"))["queued"]

            async def read_then_finish(*args, **kwargs):
                clock.time.return_value = 102
                self.assertIsNone((await self.request(mail, "read", CODEX, id=message_id))["message"])
                message = (await self.request(mail, "read", CLAUDE, id=message_id))["message"]
                self.assertEqual(message["text"], "Вопрос")
                return True

            deliver = AsyncMock(side_effect=[True])
            with patch.object(bridge, "deliver", read_then_finish):
                await self.notify(mail)
            with patch.object(bridge, "deliver", deliver):
                clock.time.return_value = 1002
                await self.notify(mail)
                deliver.assert_not_awaited()
                await self.request(mail, "read", CLAUDE, id=message_id)
                status = await self.request(mail, "status", CODEX, id=message_id)
                self.assertEqual(status["status"], "read")
                self.assertEqual(status["read_at"], utc_timestamp(102))
                self.assertEqual(status["next_retry_at"], utc_timestamp(3702))

                clock.time.return_value = 3702
                await self.notify(mail)
                deliver.assert_awaited_once()
                self.assertEqual(mail.next_notice_at(), 7302)
                await self.request(mail, "ack", CLAUDE, id=message_id)
                self.assertIsNone(mail.next_notice_at())

    def test_existing_database_is_upgraded(self):
        with closing(sqlite3.connect(self.database)) as old:
            with old:
                old.execute("""
                    CREATE TABLE messages (
                        id TEXT PRIMARY KEY,
                        sender TEXT NOT NULL,
                        recipient TEXT NOT NULL,
                        body TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        reply_to TEXT UNIQUE,
                        acknowledged INTEGER NOT NULL DEFAULT 0,
                        retry_at REAL NOT NULL DEFAULT 0
                    )
                """)
                old.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, NULL, ?, 0)", [
                    ("pending", CLAUDE, CODEX, "Привет", "2026-12-01T10:00:00+00:00", 0),
                    ("handled", CODEX, CLAUDE, "Готово", "2026-12-01T10:00:00+00:00", 1),
                ])

        with closing(MailStore(self.database, bridge.MAX_PENDING)) as mail:
            self.assertEqual(mail.status(CLAUDE, "handled")["status"], "acknowledged")
            self.assertIsNone(mail.status(CLAUDE, "handled")["notified_at"])
            self.assertIsNone(mail.status(CLAUDE, "handled")["task"])
            self.assertEqual(mail.pending_notices(100.0)[0]["text"], "Привет")
            self.assertEqual(mail.session_language(CODEX), "ru")
            self.assertTrue(mail.reserve_notice("pending", 100.0))
            mail.record_notice("pending", 100.0)

        with closing(MailStore(self.database, bridge.MAX_PENDING)) as mail:
            self.assertEqual(mail.status(CODEX, "pending")["status"], "notified")

    def test_skill_is_installed_for_both_clients_with_a_working_command(self):
        home = self.database.parent / "home"
        for client in (".codex", ".claude"):
            (home / client).mkdir(parents=True)
        with patch.dict(os.environ, {"HOME": str(home)}):
            os.environ.pop("CODEX_HOME", None)
            installed = bridge.install_skill(self.socket)
            self.assertEqual(bridge.install_skill(self.socket), installed)
        self.assertEqual(installed, [str(home / client / "skills" / bridge.SKILL / "SKILL.md") for client in (".codex", ".claude")])
        for path in installed:
            text = Path(path).read_text()
            self.assertNotIn("{{BRIDGE}}", text)
            self.assertTrue(text.startswith(f"---\nname: {bridge.SKILL}\n"))
            command = next(line for line in text.splitlines() if "bridge.py" in line)
            self.assertEqual(shlex.split(command)[-1], str(self.socket))

    def test_skill_is_not_installed_without_clients(self):
        home = self.database.parent / "empty"
        home.mkdir()
        with patch.dict(os.environ, {"HOME": str(home)}):
            os.environ.pop("CODEX_HOME", None)
            with self.assertRaises(BridgeError):
                bridge.install_skill(self.socket)


if __name__ == "__main__":
    unittest.main()
