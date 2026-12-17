import asyncio
import inspect
import logging
import tempfile
import unittest
from pathlib import Path

from assistant.claude_runner import AgentResult
from assistant.sessions import SessionStore, conversation_key
from assistant.slack_bot import (
    HELP_TEXT,
    SlackAssistant,
    SlackReplyStream,
    strip_bot_mention,
)


class Resp:
    def __init__(self, data):
        self.data = data


class FakeWeb:
    def __init__(self):
        self.calls = []
        self._counter = 0

    async def auth_test(self):
        return Resp({"user_id": "UBOT"})

    async def chat_postMessage(self, channel, thread_ts=None, text=""):
        self._counter += 1
        ts = f"{self._counter}.0001"
        self.calls.append(("post", channel, thread_ts, text, ts))
        return Resp({"ok": True, "ts": ts, "channel": channel})

    async def chat_update(self, channel, ts, text):
        self.calls.append(("update", channel, ts, text, ts))
        return Resp({"ok": True, "ts": ts})


class FakeRunner:
    def __init__(self, text="**Готово**", session_id="sess-1", raise_error=None, stream=False):
        self.text = text
        self.session_id = session_id
        self.raise_error = raise_error
        self.stream = stream
        self.calls = []

    async def run(self, prompt, session_id=None, on_update=None):
        self.calls.append({"prompt": prompt, "session_id": session_id})
        if self.raise_error:
            raise self.raise_error
        if self.stream and on_update:
            outcome = on_update("Частичный ответ", "Ищу в логах")
            if inspect.isawaitable(outcome):
                await outcome
        return AgentResult(text=self.text, session_id=self.session_id)


class SlackBotTests(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SessionStore(Path(self.tmp.name) / "sessions.db")
        self.web = FakeWeb()
        self.runner = FakeRunner()
        self.bot = SlackAssistant(
            runner=self.runner,
            store=self.store,
            web=self.web,
            min_update_interval=0.0,
        )

    def tearDown(self):
        logging.disable(logging.NOTSET)
        self.store.close()
        self.tmp.cleanup()

    def run_event(self, event, **kwargs):
        asyncio.run(self.bot.handle_event(event, **kwargs))

    def test_strip_mention(self):
        self.assertEqual(strip_bot_mention("<@UBOT> привет &amp; пока", "UBOT"), "привет & пока")
        self.assertEqual(strip_bot_mention("<@UBOT|claude> hi", "UBOT"), "hi")

    def test_dm_conversation_and_followup_resume(self):
        event = {
            "type": "message",
            "channel": "D111",
            "channel_type": "im",
            "user": "U1",
            "text": "привет",
            "ts": "10.1",
            "event_ts": "10.1",
        }
        self.run_event(event, bot_user_id="UBOT")
        self.assertEqual(len(self.runner.calls), 1)
        self.assertEqual(self.runner.calls[0], {"prompt": "привет", "session_id": None})
        self.assertEqual(self.store.get(conversation_key("D111", "dm")), "sess-1")
        # placeholder is posted directly in DM (no thread_ts), then updated
        self.assertEqual(self.web.calls[0][0], "post")
        self.assertIsNone(self.web.calls[0][2])
        self.assertEqual(self.web.calls[-1][0], "update")
        self.assertEqual(self.web.calls[-1][3], "*Готово*")

        # Next top-level DM continues the same conversation/session.
        self.runner.session_id = "sess-1"
        followup = {
            "type": "message",
            "channel": "D111",
            "channel_type": "im",
            "user": "U1",
            "text": "ещё вопрос",
            "ts": "10.2",
            "event_ts": "10.2",
        }
        self.run_event(followup, bot_user_id="UBOT")
        self.assertEqual(self.runner.calls[-1], {"prompt": "ещё вопрос", "session_id": "sess-1"})

        # A DM reply inside a thread resumes the same session and replies in that thread.
        thread_reply = {
            "type": "message",
            "channel": "D111",
            "channel_type": "im",
            "user": "U1",
            "text": "ответ в треде",
            "ts": "10.3",
            "thread_ts": "10.1",
            "event_ts": "10.3",
        }
        self.run_event(thread_reply, bot_user_id="UBOT")
        self.assertEqual(self.runner.calls[-1]["session_id"], "sess-1")
        posts = [c for c in self.web.calls if c[0] == "post"]
        self.assertEqual(posts[-1][2], "10.1")

    def test_channel_mention_reply_and_thread_followup_without_mention(self):
        mention_event = {
            "type": "app_mention",
            "channel": "C123",
            "user": "U1",
            "text": "<@UBOT> проверь логи",
            "ts": "20.1",
            "event_ts": "20.1",
        }
        self.run_event(mention_event, is_mention=True, bot_user_id="UBOT")
        self.assertEqual(self.runner.calls[-1]["prompt"], "проверь логи")
        self.assertEqual(self.store.get(conversation_key("C123", "20.1")), "sess-1")
        posts = [c for c in self.web.calls if c[0] == "post"]
        self.assertEqual(posts[0][2], "20.1")

        followup = {
            "type": "message",
            "channel": "C123",
            "channel_type": "channel",
            "user": "U1",
            "text": "спасибо, теперь по второму сервису",
            "ts": "20.2",
            "thread_ts": "20.1",
            "event_ts": "20.2",
        }
        self.run_event(followup, bot_user_id="UBOT")
        self.assertEqual(len(self.runner.calls), 2)
        self.assertEqual(self.runner.calls[-1]["session_id"], "sess-1")

        # Top-level channel message without mention is ignored.
        self.run_event(
            {
                "type": "message",
                "channel": "C123",
                "channel_type": "channel",
                "user": "U1",
                "text": "просто болтаем",
                "ts": "30.1",
                "event_ts": "30.1",
            },
            bot_user_id="UBOT",
        )
        self.assertEqual(len(self.runner.calls), 2)

    def test_ignores_bot_messages_subtypes_and_duplicates(self):
        base = {
            "type": "message",
            "channel": "D111",
            "channel_type": "im",
            "user": "U1",
            "text": "hi",
            "ts": "10.1",
            "event_ts": "10.1",
        }
        self.run_event({**base, "bot_id": "B1"}, bot_user_id="UBOT")
        self.run_event({**base, "subtype": "message_changed"}, bot_user_id="UBOT")
        self.run_event({**base, "user": "UBOT"}, bot_user_id="UBOT")
        self.assertEqual(len(self.runner.calls), 0)

        self.run_event(base, bot_user_id="UBOT")
        self.assertEqual(len(self.runner.calls), 1)
        # Duplicate delivery (e.g. app_mention + message event) is ignored.
        self.run_event(base, bot_user_id="UBOT")
        self.assertEqual(len(self.runner.calls), 1)

    def test_commands_help_and_reset(self):
        self.store.set(conversation_key("D111", "dm"), "old-session")
        self.run_event(
            {
                "type": "message",
                "channel": "D111",
                "channel_type": "im",
                "user": "U1",
                "text": "!new",
                "ts": "10.2",
                "event_ts": "10.2",
            },
            bot_user_id="UBOT",
        )
        self.assertEqual(len(self.runner.calls), 0)
        self.assertIsNone(self.store.get(conversation_key("D111", "dm")))
        self.assertIn("очищен", self.web.calls[-1][3])

        self.run_event(
            {
                "type": "message",
                "channel": "D111",
                "channel_type": "im",
                "user": "U1",
                "text": "!help",
                "ts": "10.3",
                "event_ts": "10.3",
            },
            bot_user_id="UBOT",
        )
        self.assertEqual(self.web.calls[-1][3], HELP_TEXT)

    def test_streaming_updates_and_long_response_split(self):
        bot = SlackAssistant(
            runner=FakeRunner(text="**bold** " + "x" * 100, stream=True),
            store=self.store,
            web=self.web,
            min_update_interval=0.0,
            message_limit=60,
        )
        asyncio.run(
            bot.handle_event(
                {
                    "type": "message",
                    "channel": "D222",
                    "channel_type": "im",
                    "user": "U1",
                    "text": "hi",
                    "ts": "40.1",
                    "event_ts": "40.1",
                },
                bot_user_id="UBOT",
            )
        )
        updates = [c for c in self.web.calls if c[0] == "update"]
        self.assertTrue(any("Частичный ответ" in c[3] and "Ищу в логах" in c[3] for c in updates))
        posts = [c for c in self.web.calls if c[0] == "post"]
        self.assertGreaterEqual(len(posts), 2)  # placeholder + overflow chunks
        for post in posts[1:]:
            self.assertIsNone(post[2])
            self.assertLessEqual(len(post[3]), 60)

    def test_runner_exception_reports_error_in_thread(self):
        bot = SlackAssistant(
            runner=FakeRunner(raise_error=RuntimeError("boom secret-token")),
            store=self.store,
            web=self.web,
            min_update_interval=0.0,
        )
        asyncio.run(
            bot.handle_event(
                {
                    "type": "message",
                    "channel": "D333",
                    "channel_type": "im",
                    "user": "U1",
                    "text": "hi",
                    "ts": "50.1",
                    "event_ts": "50.1",
                },
                bot_user_id="UBOT",
            )
        )
        self.assertEqual(self.web.calls[-1][0], "update")
        self.assertIn("⚠️", self.web.calls[-1][3])
        self.assertIn("Не удалось обработать сообщение", self.web.calls[-1][3])


class SlackReplyStreamTests(unittest.TestCase):
    def test_throttling_and_tail_truncate(self):
        web = FakeWeb()
        now = [100.0]
        stream = SlackReplyStream(
            web=web,
            channel="C1",
            thread_ts="1.1",
            placeholder_ts="1.1",
            min_interval=5.0,
            limit=40,
            clock=lambda: now[0],
        )

        async def scenario():
            await stream.update("a" * 30)
            now[0] += 1.0
            await stream.update("b" * 30)  # throttled
            now[0] += 10.0
            await stream.update("b" * 100)  # tail-truncated
            await stream.finalize("done")

        asyncio.run(scenario())
        updates = [c for c in web.calls if c[0] == "update"]
        self.assertEqual(len(updates), 3)
        self.assertLessEqual(len(updates[1][3]), 40)
        self.assertTrue(updates[1][3].startswith("…"))
        self.assertEqual(updates[-1][3], "done")


if __name__ == "__main__":
    unittest.main()
