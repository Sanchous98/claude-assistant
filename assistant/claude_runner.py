"""Wrapper around Claude Agent SDK's ClaudeSDKClient for Slack conversations."""

from __future__ import annotations

import inspect
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from .config import env

UpdateCallback = Callable[[str, str | None], Awaitable[None] | None]


@dataclass
class AgentResult:
    text: str
    session_id: str | None
    is_error: bool = False
    error: str | None = None
    num_turns: int | None = None
    duration_ms: int | None = None
    total_cost_usd: float | None = None


def _tool_status(name: str) -> str:
    mapping = {
        "Bash": "Выполняю команду",
        "Read": "Читаю файл",
        "Write": "Записываю файл",
        "Edit": "Редактирую файл",
        "Glob": "Ищу файлы",
        "Grep": "Ищу по коду",
        "WebFetch": "Загружаю страницу",
        "WebSearch": "Ищу в интернете",
        "TodoWrite": "Обновляю план",
        "Task": "Запускаю подзадачу",
        "mcp__ops__slack_post_message": "Пишу в Slack",
        "mcp__ops__slack_list_channels": "Смотрю каналы Slack",
        "mcp__splunk__splunk_search": "Ищу в логах Splunk",
        "mcp__ops__splunk_search": "Ищу в логах Splunk",
        "mcp__ops__github_create_issue": "Создаю issue в GitHub",
        "mcp__ops__memory_save_note": "Сохраняю заметку в память",
        "mcp__ops__memory_search_notes": "Ищу в памяти",
        "mcp__ops__memory_read_note": "Читаю заметку",
        "mcp__ops__memory_list_notes": "Смотрю заметки",
        "mcp__ops__memory_delete_note": "Удаляю заметку",
    }
    return mapping.get(name, f"Инструмент {name}")


class ClaudeRunner:
    """Runs one prompt per call, resuming a persisted Claude session when given."""

    def __init__(
        self,
        workdir: str | Path = "/workspace",
        model: str | None = None,
        mcp_command: str = "/usr/local/bin/ops-mcp",
        mcp_args: list[str] | None = None,
        splunk_mcp_command: str = "/usr/local/bin/splunk-mcp",
        mcp_config_path: str | Path | None = None,
        system_prompt_append: str = "",
        cli_path: str | None = None,
        client_factory: Callable[[Any], Any] | None = None,
        sdk_loader: Callable[[], Any] | None = None,
    ) -> None:
        self.workdir = str(workdir)
        self.model = model if model is not None else (env("ANTHROPIC_MODEL") or None)
        self.mcp_command = mcp_command
        self.mcp_args = list(mcp_args or [])
        self.splunk_mcp_command = splunk_mcp_command
        self.mcp_config_path = str(mcp_config_path) if mcp_config_path is not None else None
        self.system_prompt_append = system_prompt_append
        self.cli_path = cli_path
        self._client_factory = client_factory
        self._sdk_loader = sdk_loader
        self._sdk_cache: Any | None = None

    def _sdk(self) -> Any:
        if self._sdk_cache is not None:
            return self._sdk_cache
        if self._sdk_loader is not None:
            module = self._sdk_loader()
        else:
            import claude_agent_sdk as module  # imported lazily
        self._sdk_cache = module
        return module

    def build_options(self, session_id: str | None = None) -> Any:
        sdk = self._sdk()
        system_prompt: dict[str, Any] = {"type": "preset", "preset": "claude_code"}
        if self.system_prompt_append:
            system_prompt["append"] = self.system_prompt_append
        # Use the same shared MCP config file as Claude Code CLI/cron if available
        # (bind-mounted from config/mcp.json into /workspace/.mcp.json). Fall back
        # to built-in ops + splunk stdio servers when running outside the image.
        raw_config_path = self.mcp_config_path or env("MCP_CONFIG_PATH", "/workspace/.mcp.json")
        config_path = Path(raw_config_path)
        if config_path.is_file():
            mcp_servers: Any = str(config_path)
        else:
            mcp_servers = {
                "ops": {
                    "type": "stdio",
                    "command": self.mcp_command,
                    "args": self.mcp_args,
                },
                "splunk": {
                    "type": "stdio",
                    "command": self.splunk_mcp_command,
                    "args": [],
                },
            }
        kwargs: dict[str, Any] = {
            "cwd": self.workdir,
            "system_prompt": system_prompt,
            "tools": {"type": "preset", "preset": "claude_code"},
            "permission_mode": "bypassPermissions",
            "mcp_servers": mcp_servers,
            "strict_mcp_config": True,
            "setting_sources": ["user", "project"],
            "include_partial_messages": True,
        }
        if self.model:
            kwargs["model"] = self.model
        if self.cli_path:
            kwargs["cli_path"] = self.cli_path
        if session_id:
            kwargs["resume"] = session_id
        return sdk.ClaudeAgentOptions(**kwargs)

    def _make_client(self, options: Any) -> Any:
        if self._client_factory is not None:
            return self._client_factory(options)
        sdk = self._sdk()
        return sdk.ClaudeSDKClient(options=options)

    @staticmethod
    async def _notify(
        on_update: UpdateCallback | None, text: str, status: str | None
    ) -> None:
        if on_update is None:
            return
        try:
            outcome = on_update(text, status)
            if inspect.isawaitable(outcome):
                await outcome
        except Exception as exc:  # noqa: BLE001 - progress rendering must not break the reply
            print(f"claude-runner: on_update callback failed: {exc}", file=sys.stderr)

    async def run(
        self,
        prompt: str,
        session_id: str | None = None,
        on_update: UpdateCallback | None = None,
    ) -> AgentResult:
        prompt = str(prompt or "").strip()
        if not prompt:
            raise ValueError("prompt must not be empty")
        sdk = self._sdk()
        options = self.build_options(session_id=session_id)
        client = self._make_client(options)

        answer_parts: list[str] = []
        stream_text = ""
        status: str | None = "Думаю…"
        final_session_id: str | None = session_id
        result_message: Any = None

        async with client:
            await client.query(prompt)
            async for message in client.receive_response():
                message_session = getattr(message, "session_id", None)
                if isinstance(message_session, str) and message_session:
                    final_session_id = message_session
                parent_tool_use_id = getattr(message, "parent_tool_use_id", None)
                if parent_tool_use_id:
                    continue

                if isinstance(message, sdk.SystemMessage):
                    if message.subtype == "init" and isinstance(message.data, dict):
                        data_session = message.data.get("session_id")
                        if isinstance(data_session, str) and data_session:
                            final_session_id = data_session
                    continue

                if isinstance(message, sdk.StreamEvent):
                    event = message.event if isinstance(message.event, dict) else {}
                    if event.get("type") == "content_block_delta":
                        delta = event.get("delta") or {}
                        if isinstance(delta, dict) and delta.get("type") == "text_delta":
                            text_delta = delta.get("text")
                            if isinstance(text_delta, str) and text_delta:
                                stream_text += text_delta
                                current_text = "\n\n".join(answer_parts) + stream_text
                                await self._notify(on_update, current_text, status)
                    elif event.get("type") == "content_block_start":
                        block = event.get("content_block") or {}
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            tool_name = block.get("name")
                            if isinstance(tool_name, str) and tool_name:
                                status = _tool_status(tool_name)
                                current_text = "\n\n".join(answer_parts) + stream_text
                                await self._notify(on_update, current_text, status)
                    continue

                if isinstance(message, sdk.AssistantMessage):
                    had_text = False
                    tool_statuses: list[str] = []
                    for block in message.content or []:
                        if isinstance(block, sdk.TextBlock):
                            text = (block.text or "").strip()
                            if text:
                                answer_parts.append(text)
                                had_text = True
                        elif isinstance(block, sdk.ToolUseBlock):
                            tool_statuses.append(_tool_status(block.name))
                    stream_text = ""
                    if tool_statuses:
                        status = tool_statuses[-1]
                    elif had_text:
                        status = None
                    await self._notify(on_update, "\n\n".join(answer_parts), status)
                    continue

                if isinstance(message, sdk.UserMessage):
                    content = message.content
                    has_tool_result = getattr(message, "tool_use_result", None) is not None
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, sdk.ToolResultBlock):
                                has_tool_result = True
                                break
                    if has_tool_result:
                        status = "Анализирую результат…"
                        await self._notify(
                            on_update, "\n\n".join(answer_parts), status
                        )
                    continue

                if isinstance(message, sdk.ResultMessage):
                    result_message = message
                    if isinstance(message.session_id, str) and message.session_id:
                        final_session_id = message.session_id
                    break

        if result_message is None:
            return AgentResult(
                text="",
                session_id=final_session_id,
                is_error=True,
                error="Claude did not return a result",
            )

        final_text = "\n\n".join(part for part in answer_parts if part).strip()
        if not final_text and isinstance(result_message.result, str):
            final_text = result_message.result.strip()
        is_error = bool(result_message.is_error)
        error_text: str | None = None
        if is_error:
            pieces: list[str] = []
            if isinstance(result_message.result, str) and result_message.result.strip():
                pieces.append(result_message.result.strip())
            errors = getattr(result_message, "errors", None) or []
            if isinstance(errors, list):
                pieces.extend(str(item) for item in errors if item)
            error_text = "; ".join(pieces) or f"Claude error ({result_message.subtype})"
            if not final_text:
                final_text = error_text
        return AgentResult(
            text=final_text,
            session_id=final_session_id,
            is_error=is_error,
            error=error_text,
            num_turns=getattr(result_message, "num_turns", None),
            duration_ms=getattr(result_message, "duration_ms", None),
            total_cost_usd=getattr(result_message, "total_cost_usd", None),
        )
