import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from assistant.claude_runner import ClaudeRunner


class FakeOptions:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class TextBlock:
    def __init__(self, text):
        self.text = text


class ToolUseBlock:
    def __init__(self, name):
        self.name = name
        self.id = "tool-1"
        self.input = {}


class ToolResultBlock:
    def __init__(self, content="ok"):
        self.content = content
        self.tool_use_id = "tool-1"
        self.is_error = False


class SystemMessage:
    def __init__(self, subtype="init", data=None):
        self.subtype = subtype
        self.data = data or {}


class StreamEvent:
    def __init__(self, event, parent_tool_use_id=None):
        self.event = event
        self.parent_tool_use_id = parent_tool_use_id
        self.session_id = "sess-stream"


class AssistantMessage:
    def __init__(self, content, parent_tool_use_id=None, session_id=None):
        self.content = content
        self.model = "fake"
        self.parent_tool_use_id = parent_tool_use_id
        self.session_id = session_id


class UserMessage:
    def __init__(self, content=None, tool_use_result=None):
        self.content = content
        self.tool_use_result = tool_use_result
        self.parent_tool_use_id = None


class ResultMessage:
    def __init__(
        self,
        subtype="success",
        is_error=False,
        session_id="sess-final",
        result=None,
        errors=None,
        num_turns=2,
        duration_ms=123,
        total_cost_usd=0.01,
    ):
        self.subtype = subtype
        self.duration_ms = duration_ms
        self.duration_api_ms = 100
        self.is_error = is_error
        self.num_turns = num_turns
        self.session_id = session_id
        self.result = result
        self.errors = errors
        self.total_cost_usd = total_cost_usd


def fake_sdk():
    return SimpleNamespace(
        ClaudeAgentOptions=FakeOptions,
        ClaudeSDKClient=object,
        SystemMessage=SystemMessage,
        StreamEvent=StreamEvent,
        AssistantMessage=AssistantMessage,
        UserMessage=UserMessage,
        ResultMessage=ResultMessage,
        TextBlock=TextBlock,
        ToolUseBlock=ToolUseBlock,
        ToolResultBlock=ToolResultBlock,
    )


class FakeClient:
    def __init__(self, messages):
        self.messages = messages
        self.queries = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def query(self, prompt):
        self.queries.append(prompt)

    async def receive_response(self):
        for message in self.messages:
            yield message


class ClaudeRunnerTests(unittest.TestCase):
    def make_runner(self, messages, **kwargs):
        captured = {}
        options_seen = []

        def factory(options):
            options_seen.append(options)
            client = FakeClient(messages)
            captured["client"] = client
            return client

        runner = ClaudeRunner(
            client_factory=factory,
            sdk_loader=fake_sdk,
            **kwargs,
        )
        return runner, captured, options_seen

    def test_build_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".mcp.json"
            config_path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "ops": {"type": "stdio", "command": "/usr/local/bin/ops-mcp"},
                            "splunk": {"type": "stdio", "command": "/usr/local/bin/splunk-mcp"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            runner, _, _ = self.make_runner(
                [],
                model="claude-sonnet-5",
                system_prompt_append="extra",
                mcp_config_path=config_path,
            )
            opts = runner.build_options(session_id="sess-old")
            kw = opts.kwargs
            self.assertEqual(kw["cwd"], "/workspace")
            self.assertEqual(kw["permission_mode"], "bypassPermissions")
            self.assertEqual(kw["model"], "claude-sonnet-5")
            self.assertEqual(kw["resume"], "sess-old")
            self.assertTrue(kw["strict_mcp_config"])
            self.assertEqual(kw["setting_sources"], ["user", "project"])
            self.assertTrue(kw["include_partial_messages"])
            # Shared config file path is passed to Claude Agent SDK/CLI.
            self.assertEqual(kw["mcp_servers"], str(config_path))
            self.assertEqual(kw["system_prompt"]["append"], "extra")
            self.assertEqual(kw["system_prompt"]["preset"], "claude_code")

            opts2 = runner.build_options(session_id=None)
            self.assertNotIn("resume", opts2.kwargs)

        # Missing config path falls back to built-in ops + splunk stdio definitions.
        fallback_runner, _, _ = self.make_runner(
            [], mcp_config_path="/nonexistent/mcp.json"
        )
        fallback = fallback_runner.build_options()
        mcp = fallback.kwargs["mcp_servers"]
        self.assertEqual(mcp["ops"]["command"], "/usr/local/bin/ops-mcp")
        self.assertEqual(mcp["splunk"]["command"], "/usr/local/bin/splunk-mcp")

    def test_run_streams_tool_status_and_final_text(self):
        messages = [
            SystemMessage("init", {"session_id": "sess-initial"}),
            StreamEvent({"type": "content_block_start", "content_block": {"type": "tool_use", "name": "mcp__splunk__splunk_search"}}),
            StreamEvent({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Привет"}}),
            AssistantMessage([TextBlock("Привет"), ToolUseBlock("mcp__splunk__splunk_search")]),
            UserMessage(content=[ToolResultBlock()], tool_use_result={"ok": True}),
            # A subagent message must be ignored.
            AssistantMessage([TextBlock("subagent text")], parent_tool_use_id="parent-1"),
            AssistantMessage([TextBlock("Готово")], session_id="sess-mid"),
            ResultMessage(result="Готово"),
        ]
        runner, captured, options_seen = self.make_runner(messages)
        updates = []

        async def on_update(text, status):
            updates.append((text, status))

        result = asyncio.run(runner.run("hello", session_id="sess-old", on_update=on_update))
        self.assertEqual(captured["client"].queries, ["hello"])
        self.assertEqual(options_seen[0].kwargs["resume"], "sess-old")
        self.assertFalse(result.is_error)
        self.assertEqual(result.text, "Привет\n\nГотово")
        self.assertEqual(result.session_id, "sess-final")
        self.assertEqual(result.num_turns, 2)
        self.assertNotIn("subagent text", result.text)
        self.assertTrue(any("Splunk" in (status or "") for _, status in updates))
        self.assertTrue(any("Анализирую результат" in (status or "") for _, status in updates))
        self.assertTrue(any("Привет" in text for text, _ in updates))

    def test_run_error_result_and_missing_result(self):
        runner, _, _ = self.make_runner(
            [ResultMessage(subtype="error", is_error=True, session_id="sess-err", result="rate limited")]
        )
        result = asyncio.run(runner.run("hi"))
        self.assertTrue(result.is_error)
        self.assertIn("rate limited", result.error or "")
        self.assertEqual(result.session_id, "sess-err")

        runner2, _, _ = self.make_runner([SystemMessage("init", {})])
        result2 = asyncio.run(runner2.run("hi"))
        self.assertTrue(result2.is_error)
        self.assertIn("did not return a result", result2.error or "")

        with self.assertRaises(ValueError):
            asyncio.run(runner.run("   "))


if __name__ == "__main__":
    unittest.main()
