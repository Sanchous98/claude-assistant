"""Slack Socket Mode bot: full two-way dialogue with Claude per thread.

Events handled:
  * DM messages (message.im)
  * @mentions in channels (app_mention / message.channels with mention)
  * follow-up messages in threads where a conversation already exists

Conversation state is keyed by (channel, thread root ts); the Claude Agent SDK
session id is persisted in SQLite so context survives bot/container restarts.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import sys
import time
from typing import Any

from .claude_runner import AgentResult, ClaudeRunner
from .config import env
from .sessions import SessionStore, conversation_key
from .slack_format import split_slack_message, tail_truncate, to_slack_mrkdwn

logger = logging.getLogger("assistant.slack_bot")

HELP_TEXT = (
    "Я — Claude-ассистент разработки. Пишите мне в личку или упоминайте в канале (`@Claude ...`).\n"
    "• В личке — один непрерывный диалог; продолжайте писать сообщения, контекст сохраняется.\n"
    "• В каналах отвечаю в ветке под сообщением; продолжайте писать в ветке без повторного упоминания.\n"
    "• `!new` — сбросить контекст (новый диалог в личке или новая ветка/сессия в канале).\n"
    "• `!help` — показать эту справку.\n"
    "Я умею смотреть исходники в /workspace/project, искать в логах Splunk, "
    "создавать GitHub issues, писать в Slack, выполнять команды/скрипты и сохранять заметки в память."
)


def strip_bot_mention(text: str, bot_user_id: str | None) -> str:
    value = str(text or "")
    if bot_user_id:
        value = re.sub(
            rf"<@{re.escape(bot_user_id)}(?:\|[^>]+)?>", " ", value
        )
    value = html.unescape(value)
    value = re.sub(r"[ \t]+", " ", value)
    return value.strip()


def _response_data(response: Any) -> dict[str, Any]:
    data = getattr(response, "data", None)
    if isinstance(data, dict):
        return data
    if isinstance(response, dict):
        return response
    return {}


class SlackReplyStream:
    """Posts/updates a placeholder message while Claude works, then finalizes."""

    def __init__(
        self,
        web: Any,
        channel: str,
        thread_ts: str | None,
        placeholder_ts: str,
        min_interval: float = 1.0,
        limit: int = 3900,
        clock=time.monotonic,
    ) -> None:
        self.web = web
        self.channel = channel
        self.thread_ts = thread_ts
        self.placeholder_ts = placeholder_ts
        self.min_interval = min_interval
        self.limit = limit
        self._clock = clock
        self._last_update = 0.0
        self._last_text = "_⏳ Думаю…_"
        self._finalized = False

    async def update(self, answer_text: str, status: str | None = None, force: bool = False) -> None:
        if self._finalized:
            return
        now = self._clock()
        if not force and (now - self._last_update) < self.min_interval:
            return
        answer = to_slack_mrkdwn(str(answer_text or "")).strip()
        status_line = f"_⏳ {status}_" if status else ""
        if answer and status_line:
            display = f"{answer}\n\n{status_line}"
        elif answer:
            display = answer
        else:
            display = status_line or "_⏳ Думаю…_"
        if len(display) > self.limit:
            display = tail_truncate(display, self.limit)
        if display == self._last_text:
            return
        self._last_update = now
        self._last_text = display
        await self.web.chat_update(
            channel=self.channel, ts=self.placeholder_ts, text=display
        )

    async def finalize(self, final_markdown: str) -> None:
        if self._finalized:
            return
        text = to_slack_mrkdwn((final_markdown or "").strip() or "Готово.").strip() or "Готово."
        chunks = split_slack_message(text, self.limit) or ["Готово."]
        await self.web.chat_update(
            channel=self.channel, ts=self.placeholder_ts, text=chunks[0]
        )
        for chunk in chunks[1:]:
            kwargs: dict[str, Any] = {"channel": self.channel, "text": chunk}
            if self.thread_ts:
                kwargs["thread_ts"] = self.thread_ts
            await self.web.chat_postMessage(**kwargs)
        self._finalized = True

    async def fail(self, message: str) -> None:
        if self._finalized:
            return
        text = str(message or "").strip() or "Неизвестная ошибка"
        if len(text) > self.limit:
            text = text[: self.limit - 1] + "…"
        await self.web.chat_update(
            channel=self.channel, ts=self.placeholder_ts, text=f"⚠️ {text}"
        )
        self._finalized = True


class SlackAssistant:
    """Handles Slack events and drives ClaudeRunner with persistent sessions."""

    def __init__(
        self,
        runner: ClaudeRunner,
        store: SessionStore,
        web: Any,
        min_update_interval: float = 1.0,
        message_limit: int = 3900,
        clock=time.monotonic,
    ) -> None:
        self.runner = runner
        self.store = store
        self.web = web
        self.min_update_interval = min_update_interval
        self.message_limit = message_limit
        self.clock = clock
        self.bot_user_id: str | None = None
        self._locks: dict[str, asyncio.Lock] = {}
        self._seen: dict[tuple[str, str], float] = {}
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------- Bolt wiring
    def register(self, app: Any) -> None:
        @app.event("app_mention")
        async def _handle_app_mention(event: dict, context: Any) -> None:
            self.spawn(
                self.handle_event(
                    event,
                    is_mention=True,
                    bot_user_id=getattr(context, "bot_user_id", None),
                )
            )

        @app.event("message")
        async def _handle_message(event: dict, context: Any) -> None:
            self.spawn(
                self.handle_event(
                    event,
                    is_mention=False,
                    bot_user_id=getattr(context, "bot_user_id", None),
                )
            )

    def spawn(self, coro: Any) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)

        def _done(finished: asyncio.Task) -> None:
            self._tasks.discard(finished)
            if finished.cancelled():
                return
            exc = finished.exception()
            if exc is not None:
                logger.error("Slack event task failed", exc_info=exc)

        task.add_done_callback(_done)
        return task

    async def _ensure_bot_user_id(self, hint: str | None = None) -> str | None:
        if hint:
            self.bot_user_id = hint
            return hint
        if self.bot_user_id:
            return self.bot_user_id
        data = _response_data(await self.web.auth_test())
        user_id = data.get("user_id")
        if isinstance(user_id, str) and user_id:
            self.bot_user_id = user_id
            return user_id
        return None

    def _is_duplicate(self, event: dict) -> bool:
        channel = str(event.get("channel") or "")
        keys: list[tuple[str, str]] = []
        ts = event.get("ts")
        if ts:
            keys.append((channel, str(ts)))
        event_ts = event.get("event_ts")
        if event_ts and event_ts != ts:
            keys.append((channel, str(event_ts)))
        now = self.clock()
        if len(self._seen) > 2000:
            cutoff = now - 600.0
            self._seen = {k: v for k, v in self._seen.items() if v >= cutoff}
        if any(key in self._seen for key in keys):
            return True
        for key in keys:
            self._seen[key] = now
        return False

    # ------------------------------------------------------------ event intake
    async def handle_event(
        self,
        event: dict,
        is_mention: bool = False,
        bot_user_id: str | None = None,
    ) -> None:
        if not isinstance(event, dict):
            return
        if event.get("bot_id") or event.get("subtype"):
            return
        if not event.get("user"):
            return
        channel = event.get("channel")
        ts = event.get("ts")
        if not channel or not ts:
            return
        bot_user_id = await self._ensure_bot_user_id(bot_user_id)
        if not bot_user_id or event.get("user") == bot_user_id:
            return
        if self._is_duplicate(event):
            return

        channel = str(channel)
        ts = str(ts)
        raw_text = str(event.get("text") or "")
        channel_type = event.get("channel_type")
        is_dm = channel_type == "im" or channel.startswith("D")
        thread_ts = event.get("thread_ts")
        mention_pattern = rf"<@{re.escape(bot_user_id)}(?:\|[^>]+)?>"
        mentioned = is_mention or bool(re.search(mention_pattern, raw_text))

        if is_dm:
            # One continuous dialogue per DM channel; `!new` resets it.
            key = conversation_key(channel, "dm")
            reply_thread_ts: str | None = str(thread_ts) if thread_ts else None
        else:
            root_ts = str(thread_ts) if thread_ts else ts
            if not mentioned:
                # Only continue existing bot conversations in threads.
                if not (thread_ts and self.store.has(conversation_key(channel, str(thread_ts)))):
                    return
            key = conversation_key(channel, root_ts)
            reply_thread_ts = root_ts

        async def post_simple(text: str) -> None:
            kwargs: dict[str, Any] = {"channel": channel, "text": text}
            if reply_thread_ts:
                kwargs["thread_ts"] = reply_thread_ts
            await self.web.chat_postMessage(**kwargs)

        prompt = strip_bot_mention(raw_text, bot_user_id)
        lower = prompt.lower()
        if lower in {"!help", "!помощь"}:
            await post_simple(HELP_TEXT)
            return
        if lower in {"!new", "!reset", "!clear"}:
            self.store.delete(key)
            await post_simple(
                "🧹 Контекст этого диалога очищен. Следующее сообщение начнёт новую сессию."
            )
            return
        if not prompt:
            if mentioned:
                await post_simple(HELP_TEXT)
            return

        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            await self._handle_conversation_turn(
                key=key,
                channel=channel,
                reply_thread_ts=reply_thread_ts,
                prompt=prompt,
            )

    async def _handle_conversation_turn(
        self, key: str, channel: str, reply_thread_ts: str | None, prompt: str
    ) -> None:
        session_id = self.store.get(key)
        placeholder_ts: str | None = None
        stream: SlackReplyStream | None = None
        try:
            post_kwargs: dict[str, Any] = {"channel": channel, "text": "_⏳ Думаю…_"}
            if reply_thread_ts:
                post_kwargs["thread_ts"] = reply_thread_ts
            placeholder = await self.web.chat_postMessage(**post_kwargs)
            placeholder_ts = str(_response_data(placeholder).get("ts") or "")
            if not placeholder_ts:
                raise RuntimeError("Slack did not return placeholder message ts")
            stream = SlackReplyStream(
                web=self.web,
                channel=channel,
                thread_ts=reply_thread_ts,
                placeholder_ts=placeholder_ts,
                min_interval=self.min_update_interval,
                limit=self.message_limit,
                clock=self.clock,
            )

            async def on_update(answer_text: str, status: str | None) -> None:
                if stream is not None:
                    await stream.update(answer_text, status)

            result: AgentResult = await self.runner.run(
                prompt, session_id=session_id, on_update=on_update
            )
            if result.session_id and result.session_id != session_id:
                self.store.set(key, result.session_id)
            if result.is_error:
                error_text = result.error or result.text or "неизвестная ошибка"
                await stream.fail(f"Ошибка Claude: {error_text}")
            else:
                await stream.finalize(result.text)
        except Exception as exc:  # noqa: BLE001 - report failures back to Slack
            logger.exception("Failed to process Slack turn")
            if placeholder_ts:
                try:
                    if stream is not None:
                        await stream.fail(f"Не удалось обработать сообщение: {str(exc)[:500]}")
                    else:
                        await self.web.chat_update(
                            channel=channel,
                            ts=placeholder_ts,
                            text=f"⚠️ Не удалось обработать сообщение: {str(exc)[:500]}",
                        )
                except Exception:  # noqa: BLE001
                    logger.exception("Failed to update Slack placeholder with error")


def run_bot() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    bot_token = env("SLACK_BOT_TOKEN")
    app_token = env("SLACK_APP_TOKEN")
    if not bot_token or not app_token:
        raise SystemExit(
            "SLACK_BOT_TOKEN and SLACK_APP_TOKEN must be set in the container environment"
        )

    # Imported lazily so pure helpers/tests do not require Slack dependencies.
    from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
    from slack_bolt.async_app import AsyncApp
    from slack_sdk.web.async_client import AsyncWebClient

    runner = ClaudeRunner(
        workdir=env("ASSISTANT_WORKDIR", "/workspace"),
        model=env("ANTHROPIC_MODEL") or None,
    )
    store = SessionStore.from_env()
    web = AsyncWebClient(token=bot_token)
    assistant = SlackAssistant(runner=runner, store=store, web=web)
    app = AsyncApp(token=bot_token, logger=logging.getLogger("assistant.bolt"))
    assistant.register(app)

    async def _main() -> None:
        handler = AsyncSocketModeHandler(app, app_token)
        logger.info("Starting Slack Socket Mode bot")
        await handler.start_async()

    try:
        asyncio.run(_main())
    finally:
        store.close()


if __name__ == "__main__":
    run_bot()
