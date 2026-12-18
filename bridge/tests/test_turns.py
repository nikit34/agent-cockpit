import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import AsyncMock, patch

import bridge
from mail_store import READ_NOTICE_RETRY, MailStore
import session_routes
import turns


CLAUDE = "claude:00000000-0000-0000-0000-000000000001"
CODEX = "codex:00000000-0000-0000-0000-000000000002"
OTHER = "claude:00000000-0000-0000-0000-000000000003"
USER, MODEL = "user", "assistant"


class TurnTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.mail = MailStore(self.root / "bridge.sqlite3", bridge.MAX_PENDING)
        self.addCleanup(self.mail.close)
        self.paths = {address: self.root / f"{address.split(':')[1]}.jsonl" for address in (CLAUDE, CODEX, OTHER)}
        for path in self.paths.values():
            path.write_text("")
        self.turns = turns.Turns(locator=self.paths.get)
        self.throttle = {}

    def write(self, address, *records):
        with self.paths[address].open("a", encoding="utf-8") as file:
            for record in records:
                file.write(json.dumps(record, ensure_ascii=False) + "\n")

    def notified(self, sender, recipient, text, **fields):
        message_id = self.mail.post(sender, recipient, text, **fields)
        self.deliver(message_id)
        return message_id

    def deliver(self, message_id):
        now = time.time()
        self.assertTrue(self.mail.reserve_notice(message_id, now))
        self.mail.record_notice(message_id, now)

    def notice(self, message_id, **language):
        message = self.mail.message(self.mail.row(message_id))
        return session_routes.notice(self.root / "bridge.sock", message, **language)

    def step(self, now=None):
        now = time.time() if now is None else now
        followed = self.mail.followed()
        followers = self.turns.poll(followed, now)
        return bridge.apply_turns(self.mail, followers, followed, now, self.throttle)

    def claude_turn(self, address, prompt, text, *between, final="Готово", meta=True, end=True):
        records = [{"type": "user", "isMeta": meta, "promptId": prompt, "origin": {"kind": "peer"},
                    "message": {"role": USER, "content": "Another Claude session sent a message:\n" + text}},
                   {"type": "assistant", "message": {"role": MODEL, "stop_reason": "tool_use",
                                                     "content": [{"type": "tool_use", "name": "Bash", "input": {}}]}},
                   {"type": "user", "promptId": prompt, "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
                   *between]
        if final is not None:
            records.append({"type": "assistant", "message": {"role": MODEL, "stop_reason": "end_turn",
                                                             "content": [{"type": "text", "text": final}]}})
        if end:
            records.append({"type": "system", "subtype": "turn_duration"})
        self.write(address, *records)

    def codex_turn(self, text, *between, final="Сделано", aborted=False):
        records = [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                   {"type": "response_item", "payload": {"type": "message", "role": USER,
                                                         "content": [{"type": "input_text", "text": "<environment_context>cwd</environment_context>"}]}},
                   {"type": "response_item", "payload": {"type": "message", "role": USER,
                                                         "content": [{"type": "input_text", "text": text}]}},
                   *between,
                   {"type": "response_item", "payload": {"type": "message", "role": MODEL,
                                                         "content": [{"type": "output_text", "text": "Промежуточный текст"}]}}]
        if aborted:
            records.append({"type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": "t1"}})
        else:
            records.append({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1", "last_agent_message": final}})
        self.write(CODEX, *records)

    def replies(self, message_id):
        return [dict(row) for row in self.mail.db.execute("SELECT * FROM messages WHERE reply_to = ?", (message_id,))]

    def test_claude_turn_without_reply_closes_the_message_and_reports_the_last_text(self):
        message_id = self.notified(CODEX, CLAUDE, "Проверь бэкапы")
        prompt = self.notice(message_id)
        self.assertIn("Проверь бэкапы", prompt)
        self.assertIn(f"ID сообщения {message_id}", prompt)
        self.claude_turn(CLAUDE, "p1", prompt, final="Бэкапы на месте, последний за сегодня")
        self.assertTrue(self.step())
        status = self.mail.status(CODEX, message_id)
        self.assertEqual(status["status"], "acknowledged")
        self.assertIsNotNone(status["read_at"])
        [report] = self.replies(message_id)
        self.assertEqual((report["sender"], report["recipient"], report["kind"]), (CLAUDE, CODEX, "report"))
        self.assertIn("Справка моста", report["body"])
        self.assertIn("Бэкапы на месте, последний за сегодня", report["body"])
        incoming = self.notice(report["id"], recipient_language="en")
        self.assertIn(f"Bridge report about your message {message_id}", incoming)
        self.assertIn(report["body"], incoming)
        self.assertEqual(self.mail.pending_notices(time.time())[0]["id"], report["id"])

    def test_report_turn_on_the_sender_side_closes_without_a_new_report(self):
        message_id = self.notified(CODEX, CLAUDE, "Проверь бэкапы")
        self.claude_turn(CLAUDE, "p1", self.notice(message_id))
        self.step()
        [report] = self.replies(message_id)
        self.deliver(report["id"])
        self.codex_turn(self.notice(report["id"]), final="Принял справку")
        self.step()
        self.assertEqual(self.mail.status(CODEX, report["id"])["status"], "acknowledged")
        self.assertEqual(self.replies(report["id"]), [])

    def test_explicit_reply_or_post_during_the_turn_leaves_no_report(self):
        replied = self.notified(CODEX, CLAUDE, "Первое")
        self.claude_turn(CLAUDE, "p1", self.notice(replied), end=False, final=None)
        self.step()
        answer = self.mail.reply(CLAUDE, replied, "Ответ для отправителя")
        self.write(CLAUDE, {"type": "assistant", "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Итог"}]}},
                   {"type": "system", "subtype": "turn_duration"})
        self.step()
        self.assertEqual([row["id"] for row in self.replies(replied)], [answer])

        posted = self.notified(CODEX, CLAUDE, "Второе")
        self.claude_turn(CLAUDE, "p2", self.notice(posted), end=False, final=None)
        self.step()
        self.mail.post(CLAUDE, CODEX, "Итог отдельным сообщением")
        self.write(CLAUDE, {"type": "system", "subtype": "turn_duration"})
        self.step()
        self.assertEqual(self.mail.status(CODEX, posted)["status"], "acknowledged")
        self.assertEqual(self.replies(posted), [])

    def test_user_stepping_into_the_turn_hides_its_text(self):
        message_id = self.notified(CODEX, CLAUDE, "Проверь бэкапы")
        typed = {"type": "attachment", "attachment": {"type": "queued_command", "prompt": "а еще посмотри почту"}}
        self.claude_turn(CLAUDE, "p1", self.notice(message_id), typed, final="Почта: три письма от банка")
        self.step()
        [report] = self.replies(message_id)
        self.assertIn("вмешался ее пользователь", report["body"])
        self.assertNotIn("банка", report["body"])

    def test_mail_taken_into_a_turn_the_user_started_is_reported_without_its_text(self):
        message_id = self.notified(CODEX, CLAUDE, "Проверь бэкапы")
        self.write(CLAUDE,
                   {"type": "user", "promptId": "p1", "message": {"role": USER, "content": "Разбери мои заметки"}},
                   {"type": "attachment", "attachment": {"type": "queued_command", "prompt": self.notice(message_id)}},
                   {"type": "assistant", "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Заметки разобраны"}]}},
                   {"type": "system", "subtype": "turn_duration"})
        self.step()
        [report] = self.replies(message_id)
        self.assertNotIn("Заметки разобраны", report["body"])

    def test_replies_close_silently_so_two_sessions_never_answer_each_other_forever(self):
        original = self.notified(CLAUDE, OTHER, "Список")
        self.claude_turn(OTHER, "p1", self.notice(original), final="Принято")
        self.step()
        [report] = self.replies(original)
        self.deliver(report["id"])
        self.claude_turn(CLAUDE, "p9", self.notice(report["id"]), final="Хорошо")
        self.step()
        self.assertEqual(self.mail.status(CLAUDE, report["id"])["status"], "acknowledged")
        self.assertEqual(self.replies(report["id"]), [])

    def test_open_question_keeps_the_message_open_and_the_answer_turn_closes_it(self):
        goal = self.notified(CLAUDE, CODEX, "Подними стенд")
        self.codex_turn(self.notice(goal))
        self.mail.read(CODEX, goal, time.time())
        question = self.mail.ask(CODEX, "Какой регион?", about=goal)
        self.step()
        self.assertEqual(self.mail.status(CLAUDE, goal)["status"], "read")
        self.assertEqual(self.replies(goal), [])

        answer = self.mail.reply(CLAUDE, question, "Центральный")
        self.deliver(answer)
        prompt = self.notice(answer)
        self.assertIn("Какой регион?", prompt)
        self.assertIn(f"reply {goal}`", prompt)
        self.codex_turn(prompt, final="Стенд поднят в центральном регионе")
        self.step()
        self.assertEqual(self.mail.status(CODEX, answer)["status"], "acknowledged")
        [report] = self.replies(goal)
        self.assertIn("Стенд поднят в центральном регионе", report["body"])

    def test_answer_still_on_its_way_keeps_the_message_open(self):
        goal = self.notified(CLAUDE, CODEX, "Подними стенд")
        self.mail.read(CODEX, goal, time.time())
        question = self.mail.ask(CODEX, "Какой регион?", about=goal)
        answer = self.mail.reply(CLAUDE, question, "Центральный")
        self.deliver(answer)
        self.codex_turn(self.notice(goal), final="Жду ответа про регион")
        self.step()
        self.assertEqual(self.mail.status(CLAUDE, goal)["status"], "read")
        self.assertEqual(self.replies(goal), [])

        self.codex_turn(self.notice(answer), final="Стенд поднят")
        self.step()
        self.assertEqual(self.mail.status(CODEX, answer)["status"], "acknowledged")
        [report] = self.replies(goal)
        self.assertIn("Стенд поднят", report["body"])

    def test_question_without_a_reply_gets_the_last_text_as_its_answer(self):
        question = self.mail.ask(CODEX, "Применять план?", recipient=CLAUDE)
        self.deliver(question)
        self.claude_turn(CLAUDE, "p1", self.notice(question), final="Применять можно после проверки")
        self.step()
        [answer] = self.replies(question)
        self.assertEqual(answer["kind"], "answer")
        self.assertIn("Применять можно после проверки", answer["body"])

    def test_codex_turn_end_and_abort(self):
        message_id = self.notified(CLAUDE, CODEX, "Собери отчет")
        self.codex_turn(self.notice(message_id), final="Отчет собран")
        self.step()
        [report] = self.replies(message_id)
        self.assertIn("Отчет собран", report["body"])
        self.assertNotIn("Промежуточный текст", report["body"])

        stopped = self.notified(CLAUDE, CODEX, "Еще отчет")
        self.codex_turn(self.notice(stopped), aborted=True)
        self.step()
        [report] = self.replies(stopped)
        self.assertIn("вмешался ее пользователь", report["body"])

    def test_codex_user_steering_inside_the_turn_counts_as_stepping_in(self):
        message_id = self.notified(CLAUDE, CODEX, "Собери отчет")
        steer = {"type": "response_item", "payload": {"type": "message", "role": USER,
                                                      "content": [{"type": "input_text", "text": "стоп, сначала почини тесты"}]}}
        self.codex_turn(self.notice(message_id), steer, final="Тесты починены")
        self.step()
        [report] = self.replies(message_id)
        self.assertNotIn("Тесты починены", report["body"])

    def test_busy_session_postpones_repeat_notices_and_a_long_turn_keeps_the_queue(self):
        message_id = self.notified(CLAUDE, CODEX, "Собери отчет")
        now = time.time()
        self.write(CODEX, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t0"}})
        self.step(now)
        self.assertGreaterEqual(self.mail.row(message_id)["retry_at"], now + bridge.BUSY_RECHECK)

        self.write(CODEX, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                   {"type": "response_item", "payload": {"type": "message", "role": USER,
                                                         "content": [{"type": "input_text", "text": self.notice(message_id)}]}})
        later = now + bridge.THROTTLE + 1
        self.step(later)
        row = self.mail.row(message_id)
        self.assertIsNotNone(row["read_at"])
        self.assertGreaterEqual(row["busy_until"], later + READ_NOTICE_RETRY)
        self.assertEqual(self.replies(message_id), [])

    def test_notice_left_in_the_queue_of_a_closed_session_is_sent_again(self):
        message_id = self.notified(CODEX, CLAUDE, "Проверь бэкапы")
        self.write(CLAUDE, {"type": "queue-operation", "operation": "enqueue", "content": self.notice(message_id)})
        retry_at = self.mail.row(message_id)["retry_at"]
        later = retry_at - 100
        self.assertGreater(later, time.time() + turns.ACTIVE)
        self.step(later)
        self.assertEqual(self.mail.row(message_id)["retry_at"], retry_at)

    def test_quiet_after_the_final_answer_ends_a_claude_turn_without_a_duration_record(self):
        message_id = self.notified(CODEX, CLAUDE, "Проверь бэкапы")
        self.claude_turn(CLAUDE, "p1", self.notice(message_id), final="Готово", end=False)
        self.step()
        self.assertEqual(self.replies(message_id), [])
        self.step(time.time() + turns.QUIET_END + 1)
        [report] = self.replies(message_id)
        self.assertIn("Готово", report["body"])

    def test_follower_starting_mid_file_skips_the_cut_line(self):
        path = self.paths[CLAUDE]
        path.write_text("x" * 100 + "\n")
        follower = turns.Follower(CLAUDE, path)
        follower.offset, follower.partial = 50, True
        message_id = self.notified(CODEX, CLAUDE, "Проверка")
        self.claude_turn(CLAUDE, "p1", self.notice(message_id))
        follower.poll({message_id})
        self.assertIn(message_id, follower.ended)

    def test_follow_loop_closes_the_turn_and_wakes_the_notifier(self):
        message_id = self.notified(CODEX, CLAUDE, "Проверка")
        self.claude_turn(CLAUDE, "p1", self.notice(message_id))
        changed = asyncio.Event()

        async def run():
            with patch.object(bridge.asyncio, "sleep", side_effect=asyncio.CancelledError):
                with self.assertRaises(asyncio.CancelledError):
                    await bridge.follow_turns(self.mail, changed, self.turns)

        asyncio.run(run())
        self.assertTrue(changed.is_set())
        self.assertEqual(len(self.replies(message_id)), 1)

    def test_missing_transcript_is_looked_up_again_only_after_a_pause(self):
        calls = []
        lookup = turns.Turns(locator=lambda address: calls.append(address))
        now = time.time()
        lookup.poll({CODEX: {"x"}}, now)
        lookup.poll({CODEX: {"x"}}, now + 1)
        self.assertEqual(len(calls), 1)
        lookup.poll({CODEX: {"x"}}, now + turns.LOOKUP_AGAIN + 1)
        self.assertEqual(len(calls), 2)

    def handed(self, states=(), to=None):
        deliver = AsyncMock(return_value=True)
        changed = asyncio.Event()

        async def run():
            with patch.object(bridge, "deliver", deliver), patch.object(bridge, "claude_sessions", return_value=list(states)), \
                    patch.object(changed, "wait", side_effect=asyncio.CancelledError), patch.object(turns, "SETTLE", 0):
                with self.assertRaises(asyncio.CancelledError):
                    await bridge.forward_notices(self.mail, changed, "codex", self.root / "bridge.sock", None, self.turns)

        with patch.object(turns, "SETTLE", 0):
            self.step()
        asyncio.run(run())
        return [call.args[2]["id"] for call in deliver.await_args_list if to in (None, call.args[2]["to"])]

    def take_in_turn(self, message_id):
        self.codex_turn(self.notice(message_id))
        with patch.object(turns, "SETTLE", 0):
            self.step()

    def test_busy_recipient_gets_mail_one_by_one_by_priority_after_its_turn(self):
        self.write(CODEX, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "long"}})
        earlier = self.notified(CODEX, CLAUDE, "Готов отчет")
        self.mail.read(CLAUDE, earlier, time.time())
        plain = self.mail.post(CLAUDE, CODEX, "Новое поручение")
        reply = self.mail.reply(CLAUDE, earlier, "Отчет принят")
        question = self.mail.ask(CLAUDE, "Какой регион у стенда?", recipient=CODEX)
        self.assertEqual(self.handed(to=CODEX), [])

        urgent = self.mail.post(CLAUDE, CODEX, "Стоп, ветка не та", urgent=True)
        self.assertEqual(self.handed(to=CODEX), [urgent])
        self.assertEqual(self.handed(to=CODEX), [])

        self.take_in_turn(urgent)
        self.assertEqual(self.handed(to=CODEX), [question])
        self.assertEqual(self.handed(to=CODEX), [])
        self.take_in_turn(question)
        self.assertEqual(self.handed(to=CODEX), [reply])
        self.take_in_turn(reply)
        self.assertEqual(self.handed(to=CODEX), [plain])

    def test_busy_claude_session_gets_mail_when_it_is_idle_again(self):
        message_id = self.mail.post(CODEX, CLAUDE, "Проверь бэкапы")
        self.assertEqual(self.handed([{"address": CLAUDE, "status": "busy"}]), [])
        self.assertEqual(self.handed([{"address": CLAUDE, "status": "idle"}]), [message_id])

    def test_background_claude_session_with_running_shell_gets_mail(self):
        message_id = self.mail.post(CODEX, CLAUDE, "Отчет готов")
        self.assertEqual(self.handed([{"address": CLAUDE, "status": "shell"}]), [message_id])

    def test_recipient_waits_until_its_journal_was_looked_up(self):
        message_id = self.mail.post(CLAUDE, CODEX, "Собери отчет")
        self.write(CODEX, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "long"}})
        self.assertFalse(self.turns.idle(CODEX, time.time()))
        self.assertEqual(self.handed(), [])
        missing = turns.Turns(locator=lambda address: None)
        missing.poll({CODEX: set()}, time.time())
        self.assertTrue(missing.idle(CODEX, time.time()))
        self.turns = missing
        self.assertEqual(self.handed(), [message_id])

    def test_long_report_fits_into_one_message(self):
        text = session_routes.report("я" * 40_000, False, CLAUDE)
        self.assertLessEqual(len(text.encode("utf-8")), bridge.MAX_MESSAGE)
        self.assertTrue(text.endswith("[...]"))


if __name__ == "__main__":
    unittest.main()
