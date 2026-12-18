import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

import bridge
from mail_store import READ_NOTICE_RETRY, BridgeError, MailStore
import session_routes


CLAUDE = "claude:00000000-0000-0000-0000-000000000001"
CODEX = "codex:00000000-0000-0000-0000-000000000002"
OTHER = "claude:00000000-0000-0000-0000-000000000003"


class QuestionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "bridge.sqlite3"
        self.socket = Path(temporary.name) / "bridge.sock"
        self.changed = asyncio.Event()
        self.mail = MailStore(self.database, bridge.MAX_PENDING)
        self.addCleanup(lambda: self.mail.close())
        recipient = patch.object(bridge, "recipient_state", AsyncMock(return_value={}))
        recipient.start()
        self.addCleanup(recipient.stop)

    async def request(self, op, actor, **fields):
        return await bridge.route_request(self.mail, self.changed, {"op": op, "as": actor, **fields}, "codex")

    async def post(self, sender, recipient, text, **fields):
        return (await self.request("post", sender, to=recipient, text=text, **fields))["queued"]

    async def ask(self, actor, to, text):
        return (await self.request("ask", actor, to=to, text=text))["asked"]

    async def reply(self, actor, message_id, text):
        return (await self.request("reply", actor, id=message_id, text=text))["queued_reply"]

    async def delivered(self):
        deliver = AsyncMock(return_value=True)
        with patch.object(bridge, "deliver", deliver), patch.object(self.changed, "wait", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await bridge.forward_notices(self.mail, self.changed, "codex", self.socket)
        return [call.args[2]["id"] for call in deliver.await_args_list]

    async def test_answer_returns_to_the_main_goal_before_the_next_messages(self):
        goal = await self.post(CLAUDE, CODEX, "Подними базу на тестовом стенде")
        second = await self.post(CLAUDE, CODEX, "Собери отчет")
        third = await self.post(CLAUDE, CODEX, "Поправь пути в конфиге")
        self.assertEqual(await self.delivered(), [goal])
        self.assertEqual((await self.request("status", CLAUDE, id=second))["waits_for"], {"id": goal, "reason": "unread"})

        await self.request("read", CODEX, id=goal)
        question = await self.ask(CODEX, goal, "Архив не скачивается, откуда его брать?")
        self.assertEqual(await self.delivered(), [question])
        incoming = (await self.request("read", CLAUDE, id=question))["message"]
        self.assertEqual((incoming["kind"], incoming["about"]["text"]), ("question", "Подними базу на тестовом стенде"))

        late = await self.request("post", CLAUDE, to=CODEX, text="И еще одно поручение")
        self.assertEqual(late["waits_for"], {"id": question, "reason": "open_question",
                                             "text": "Архив не скачивается, откуда его брать?"})
        held = await self.request("read", CODEX, id=second)
        self.assertEqual((held["status"], held["message"], held["waits_for"]["id"]), ("held", None, question))
        self.assertEqual(await self.delivered(), [])

        answer = await self.reply(CLAUDE, question, "Возьми с зеркала")
        self.assertEqual(await self.delivered(), [answer])
        self.assertEqual((await self.request("read", CODEX, id=second))["waits_for"], {"id": answer, "reason": "unread"})
        message = (await self.request("read", CODEX, id=answer))["message"]
        self.assertEqual(message["text"], "Возьми с зеркала")
        self.assertEqual(message["question"], {"id": question, "text": "Архив не скачивается, откуда его брать?"})
        self.assertEqual(message["about"], {"id": goal, "text": "Подними базу на тестовом стенде", "open": True})
        for language in ("ru", "en"):
            self.assertIn(f"reply {goal}`", session_routes.notice(self.socket, message, recipient_language=language))

        await self.request("ack", CODEX, id=answer)
        self.assertEqual(await self.delivered(), [])
        self.assertEqual((await self.request("read", CODEX, id=second))["waits_for"], {"id": goal, "reason": "unfinished"})
        reread = (await self.request("read", CODEX, id=goal))["message"]
        self.assertEqual(reread["questions"], [{"id": question, "text": "Архив не скачивается, откуда его брать?",
                                                "answer": "Возьми с зеркала"}])

        report = await self.reply(CODEX, goal, "Установлено")
        self.assertEqual(set(await self.delivered()), {report, second})
        await self.request("read", CODEX, id=second)
        await self.request("ack", CODEX, id=second)
        self.assertEqual(await self.delivered(), [third])

    async def test_open_question_keeps_its_message_open_until_answered_or_withdrawn(self):
        goal = await self.post(CLAUDE, CODEX, "Главное")
        with self.assertRaisesRegex(BridgeError, "Read this message before"):
            await self.ask(CODEX, goal, "Что это?")
        await self.request("read", CODEX, id=goal)
        with self.assertRaisesRegex(BridgeError, "Expected an incoming message"):
            await self.ask(OTHER, goal, "Что это?")
        question = await self.ask(CODEX, goal, "Какая ветка?")
        self.assertEqual(await self.ask(CODEX, goal, "Какая ветка?"), question)
        for op in ("reply", "ack"):
            with self.assertRaisesRegex(BridgeError, f"ack {question}"):
                await self.request(op, CODEX, id=goal, text="Жду ответа")
        with self.assertRaisesRegex(BridgeError, "waiting for an answer"):
            await self.request("ack", CLAUDE, id=question)
        with self.assertRaisesRegex(BridgeError, "does not belong"):
            await self.request("ack", OTHER, id=question)

        await self.request("ack", CODEX, id=question)
        self.assertEqual((await self.request("read", CLAUDE, id=question))["status"], "acknowledged")
        with self.assertRaisesRegex(BridgeError, "withdrawn"):
            await self.reply(CLAUDE, question, "main")
        self.assertNotIn("questions", (await self.request("read", CODEX, id=goal))["message"])
        await self.reply(CODEX, goal, "Сделано")

    async def test_question_to_an_address_and_a_follow_up_keep_the_next_message_waiting(self):
        question = await self.ask(CODEX, CLAUDE, "Применять план?")
        self.assertNotIn("about", (await self.request("read", CLAUDE, id=question))["message"])
        answer = await self.reply(CLAUDE, question, "Применяй после проверки")
        following = await self.post(CLAUDE, CODEX, "Следующее")
        self.assertEqual(await self.delivered(), [answer])
        prompt = session_routes.notice(self.socket, (await self.request("read", CODEX, id=answer))["message"])
        self.assertIn("Продолжи работу, ради которой спрашивал", prompt)
        self.assertNotIn("исходное поручение", prompt)

        follow_up = await self.ask(CODEX, answer, "Проверка какая?")
        self.assertEqual((await self.request("status", CODEX, id=answer))["status"], "acknowledged")
        self.assertEqual((await self.request("read", CLAUDE, id=follow_up))["message"]["about"],
                         {"id": question, "text": "Применять план?", "open": False})
        second_answer = await self.reply(CLAUDE, follow_up, "SHA-256")
        self.assertEqual(await self.delivered(), [second_answer])
        await self.request("ack", CODEX, id=second_answer)
        self.assertEqual(await self.delivered(), [following])

    async def test_both_sides_can_ask_without_blocking_each_other(self):
        goal = await self.post(CLAUDE, CODEX, "Главное")
        await self.request("read", CODEX, id=goal)
        question = await self.ask(CODEX, goal, "Куда?")
        await self.request("read", CLAUDE, id=question)
        counter = await self.ask(CLAUDE, question, "Что значит куда?")
        self.assertEqual(await self.delivered(), [counter])
        with self.assertRaisesRegex(BridgeError, f"ack {counter}"):
            await self.reply(CLAUDE, question, "Туда")
        counter_answer = await self.reply(CODEX, counter, "В какую папку?")
        await self.request("ack", CLAUDE, id=counter_answer)
        answer = await self.reply(CLAUDE, question, "В общую")
        self.assertEqual(await self.delivered(), [answer])

    async def test_urgent_message_goes_ahead_and_other_senders_do_not_wait(self):
        goal = await self.post(CLAUDE, CODEX, "Главное")
        await self.request("read", CODEX, id=goal)
        question = await self.ask(CODEX, goal, "Куда?")
        waiting = await self.post(CLAUDE, CODEX, "Потом")
        posted = await self.request("post", CLAUDE, to=CODEX, text="Стоп, ветка не та", urgent=True)
        self.assertNotIn("waits_for", posted)
        other = await self.post(OTHER, CODEX, "Из другой сессии")
        delivered = await self.delivered()
        self.assertEqual(delivered, [posted["queued"], question, other])
        self.assertNotIn(waiting, delivered)

    async def test_already_queued_notice_yields_to_the_answer_and_is_sent_again(self):
        earlier = await self.post(CLAUDE, CODEX, "Раньше")
        await self.request("read", CODEX, id=earlier)
        await self.reply(CODEX, earlier, "Готово")
        queued = await self.post(CLAUDE, CODEX, "Уже в очереди Codex")
        self.assertIn(queued, await self.delivered())
        question = await self.ask(CODEX, earlier, "Точно все?")
        answer = await self.reply(CLAUDE, question, "Нет, проверь логи")
        self.assertEqual((await self.request("read", CODEX, id=queued))["waits_for"], {"id": answer, "reason": "unread"})
        self.assertEqual(await self.delivered(), [answer])
        await self.request("read", CODEX, id=answer)
        await self.request("ack", CODEX, id=answer)
        self.assertEqual(await self.delivered(), [queued])
        self.assertEqual((await self.request("read", CODEX, id=queued))["status"], "available")

    async def test_unfinished_message_holds_the_queue_for_an_hour_after_the_answer(self):
        clock = Mock()
        clock.time.return_value = 100
        with patch.object(bridge, "time", clock):
            goal = await self.post(CLAUDE, CODEX, "Главное")
            following = await self.post(CLAUDE, CODEX, "Потом")
            await self.request("read", CODEX, id=goal)
            question = await self.ask(CODEX, goal, "Куда?")
            clock.time.return_value = 50_000
            self.assertEqual(await self.delivered(), [question])
            answer = await self.reply(CLAUDE, question, "Туда")
            self.assertEqual(await self.delivered(), [answer])
            await self.request("read", CODEX, id=answer)
            await self.request("ack", CODEX, id=answer)
            self.assertEqual(await self.delivered(), [])
            self.assertEqual(self.mail.next_notice_at(), 50_000 + READ_NOTICE_RETRY)
            clock.time.return_value = 50_000 + READ_NOTICE_RETRY
            self.assertEqual(set(await self.delivered()), {goal, following})

    async def test_held_mail_neither_spins_the_worker_nor_keeps_a_session_open(self):
        goal = await self.post(CODEX, CLAUDE, "Главное")
        await self.post(CODEX, CLAUDE, "Потом")
        self.assertTrue(self.mail.has_unnotified(CLAUDE))
        self.assertEqual(await self.delivered(), [goal])
        await self.request("read", CLAUDE, id=goal)
        question = await self.ask(CLAUDE, goal, "Куда?")
        self.assertEqual(await self.delivered(), [question])
        await self.request("read", CODEX, id=question)
        self.assertFalse(self.mail.has_unnotified(CLAUDE))
        self.assertGreater(self.mail.next_notice_at(), 0)
        await self.reply(CODEX, question, "Туда")
        self.assertTrue(self.mail.has_unnotified(CLAUDE))

    async def test_answer_fits_into_a_full_inbox(self):
        self.mail.max_pending = 2
        goal = await self.post(CLAUDE, CODEX, "Главное")
        await self.request("read", CODEX, id=goal)
        question = await self.ask(CODEX, goal, "Куда?")
        await self.post(CLAUDE, CODEX, "Потом")
        with self.assertRaisesRegex(BridgeError, "inbox is full"):
            await self.post(CLAUDE, CODEX, "Еще")
        answer = await self.reply(CLAUDE, question, "Туда")
        self.assertEqual(await self.delivered(), [answer])

    async def test_started_task_holds_the_next_message_until_it_is_finished(self):
        task = await self.post(CLAUDE, CODEX, "[Задание 1] Проверки")
        await self.request("read", CODEX, id=task)
        await self.request("ack", CODEX, id=task)
        started = await self.request("task", CODEX, id=task, action="start", text="Начал")
        following = await self.post(CLAUDE, CODEX, "Потом")
        self.assertEqual(await self.delivered(), [started["task"]["notice_id"]])
        question = await self.ask(CODEX, task, "Какие проверки?")
        self.assertEqual((await self.request("read", CLAUDE, id=question))["message"]["task"]["state"], "in_progress")
        with self.assertRaisesRegex(BridgeError, f"ack {question}"):
            await self.request("task", CODEX, id=task, action="complete", text="Готово")
        answer = await self.reply(CLAUDE, question, "Все")
        message = (await self.request("read", CODEX, id=answer))["message"]
        self.assertIn(f"task {task} complete`", session_routes.notice(self.socket, message))
        await self.request("ack", CODEX, id=answer)
        self.assertNotIn(following, await self.delivered())
        await self.request("task", CODEX, id=task, action="complete", text="Готово")
        self.assertIn(following, await self.delivered())

    async def test_assignment_inside_a_reply_is_done_before_its_receipt(self):
        report = await self.post(CODEX, CLAUDE, "План применен")
        await self.request("read", CLAUDE, id=report)
        assignment = await self.reply(CLAUDE, report, "Принято. Дальше подготовь шаг TLS")
        following = await self.post(CLAUDE, CODEX, "Потом план компонентов")
        self.assertEqual(await self.delivered(), [assignment])
        message = (await self.request("read", CODEX, id=assignment))["message"]
        for language, phrases in (("ru", ("в этом же ходе", "просто закончи ход", "post claude:", "Дальше подготовь шаг TLS")),
                                  ("en", ("in this turn", "just end your turn", "post claude:", "Дальше подготовь шаг TLS"))):
            prompt = session_routes.notice(self.socket, message, recipient_language=language)
            for phrase in phrases:
                self.assertIn(phrase, prompt)
            self.assertNotIn("заверши обмен", prompt)
            self.assertNotIn("and stop", prompt)
        self.assertEqual(await self.delivered(), [])
        await self.request("ack", CODEX, id=assignment)
        self.assertEqual(await self.delivered(), [following])

    async def test_notices_do_not_present_bridge_limits_as_a_user_ban(self):
        message = (await self.request("read", CODEX, id=await self.post(CLAUDE, CODEX, "Проверка")))["message"]
        russian = session_routes.notice(self.socket, message)
        english = session_routes.notice(self.socket, message, recipient_language="en")
        self.assertNotIn("не меняй конфигурацию", russian)
        self.assertNotIn("configuration changes", english)
        self.assertIn("а не пользователя", russian)
        self.assertIn("not from the user", english)

    async def test_two_claude_sessions_write_to_each_other(self):
        queued = await self.post(CLAUDE, OTHER, "Список")
        message = (await self.request("read", OTHER, id=queued))["message"]
        for language, phrase in (("ru", f"от сессии Claude {CLAUDE}"),
                                 ("en", f"from session Claude {CLAUDE}")):
            self.assertIn(phrase, session_routes.notice(self.socket, message, recipient_language=language))
        answer = await self.reply(OTHER, queued, "Принято")
        self.assertEqual((await self.request("read", CLAUDE, id=answer))["message"]["text"], "Принято")
        plain = (await self.request("read", CODEX, id=await self.post(CLAUDE, CODEX, "Codex")))["message"]
        self.assertIn(f"от сессии Claude {CLAUDE}", session_routes.notice(self.socket, plain))
        with self.assertRaisesRegex(BridgeError, "your own address"):
            await self.post(CLAUDE, CLAUDE, "Себе")

    async def test_short_name_never_picks_the_sender_itself(self):
        sessions = [{"address": CLAUDE, "name": "Я"}, {"address": OTHER, "name": "Другая"}]
        with patch.object(bridge, "discover", Mock(return_value=sessions)):
            posted = await self.request("post", CLAUDE, to="claude", text="Привет", project=".")
        self.assertEqual(posted["to"], OTHER)

    async def test_existing_task_updates_never_wait_after_the_upgrade(self):
        task = await self.post(CLAUDE, CODEX, "Проверки", track_task=True)
        goal = await self.post(CODEX, CLAUDE, "Главное")
        update = (await self.request("task", CODEX, id=task, action="start", text="Начал"))["task"]["notice_id"]
        self.mail.close()
        with closing(sqlite3.connect(self.database)) as old:
            for column in ("kind", "about", "busy_until"):
                old.execute(f"ALTER TABLE messages DROP COLUMN {column}")
        self.mail = MailStore(self.database, bridge.MAX_PENDING)
        self.assertEqual(set(await self.delivered()), {task, goal, update})


if __name__ == "__main__":
    unittest.main()
