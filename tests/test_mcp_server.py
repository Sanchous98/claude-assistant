import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = str(Path(__file__).resolve().parents[1])


class MCPServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("SLACK_", "SPLUNK_", "GITHUB_"))
        }
        env["PYTHONPATH"] = PROJECT_ROOT
        env["MEMORY_DIR"] = self.tmp.name
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "assistant.mcp_server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

    def tearDown(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
        self.tmp.cleanup()

    def send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def call(self, message):
        self.send(message)
        line = self.proc.stdout.readline()
        self.assertTrue(line, "MCP server produced no response")
        return json.loads(line)

    def test_initialize_list_and_memory_flow(self):
        init = self.call(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "test"}},
            }
        )
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(init["result"]["serverInfo"]["name"], "claude-assistant-ops")
        self.assertIn("tools", init["result"]["capabilities"])

        # Notification produces no response; next request works.
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        listed = self.call({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = {tool["name"] for tool in listed["result"]["tools"]}
        self.assertEqual(
            tools,
            {
                "slack_post_message",
                "slack_list_channels",
                "github_create_issue",
                "memory_save_note",
                "memory_search_notes",
                "memory_read_note",
                "memory_list_notes",
                "memory_delete_note",
            },
        )
        self.assertNotIn("splunk_search", tools)
        for tool in listed["result"]["tools"]:
            self.assertEqual(tool["inputSchema"]["type"], "object")

        saved = self.call(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "memory_save_note",
                    "arguments": {
                        "title": "Deploy notes",
                        "content": "Rollback: git revert HEAD",
                        "tags": ["deploy"],
                    },
                },
            }
        )
        self.assertFalse(saved["result"]["isError"])
        note = json.loads(saved["result"]["content"][0]["text"])
        self.assertEqual(note["id"], "deploy-notes")

        searched = self.call(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "memory_search_notes", "arguments": {"query": "rollback"}},
            }
        )
        found = json.loads(searched["result"]["content"][0]["text"])
        self.assertEqual(found["results"][0]["id"], "deploy-notes")

        listed_notes = self.call(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "memory_list_notes", "arguments": {"tag": "deploy"}},
            }
        )
        notes = json.loads(listed_notes["result"]["content"][0]["text"])["notes"]
        self.assertEqual(len(notes), 1)

        read = self.call(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "memory_read_note", "arguments": {"id": "deploy-notes"}},
            }
        )
        self.assertEqual(json.loads(read["result"]["content"][0]["text"])["content"], "Rollback: git revert HEAD")

        deleted = self.call(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "memory_delete_note", "arguments": {"id": "deploy-notes"}},
            }
        )
        self.assertFalse(deleted["result"]["isError"])

        missing = self.call(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "memory_read_note", "arguments": {"id": "deploy-notes"}},
            }
        )
        self.assertTrue(missing["result"]["isError"])
        self.assertIn("not found", missing["result"]["content"][0]["text"].lower())

    def test_tool_errors_are_is_error_and_protocol_errors(self):
        # No Slack token in the test environment -> tool error, server stays alive.
        slack = self.call(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "slack_post_message", "arguments": {"text": "hi"}},
            }
        )
        self.assertTrue(slack["result"]["isError"])
        self.assertIn("SLACK_BOT_TOKEN", slack["result"]["content"][0]["text"])

        missing_arg = self.call(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "github_create_issue", "arguments": {}},
            }
        )
        self.assertTrue(missing_arg["result"]["isError"])
        self.assertIn("Missing required argument", missing_arg["result"]["content"][0]["text"])

        unknown_tool = self.call(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "does_not_exist", "arguments": {}},
            }
        )
        self.assertTrue(unknown_tool["result"]["isError"])

        unknown_method = self.call({"jsonrpc": "2.0", "id": 4, "method": "no/such"})
        self.assertEqual(unknown_method["error"]["code"], -32601)

        ping = self.call({"jsonrpc": "2.0", "id": 5, "method": "ping"})
        self.assertEqual(ping["result"], {})

    def test_splunk_profile_exposes_only_splunk_search(self):
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("SLACK_", "SPLUNK_", "GITHUB_"))
        }
        env["PYTHONPATH"] = PROJECT_ROOT
        proc = subprocess.Popen(
            [sys.executable, "-m", "assistant.mcp_server", "--profile", "splunk"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            def call(message):
                proc.stdin.write(json.dumps(message) + "\n")
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())

            init = call(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                }
            )
            self.assertEqual(init["result"]["serverInfo"]["name"], "claude-assistant-splunk")
            listed = call({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            tools = {tool["name"] for tool in listed["result"]["tools"]}
            self.assertEqual(tools, {"splunk_search"})
            schema = listed["result"]["tools"][0]["inputSchema"]
            self.assertEqual(schema["required"], ["query"])
            # No SPLUNK_* env in this subprocess -> tool returns isError, not a protocol crash.
            missing = call(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "splunk_search", "arguments": {"query": "index=main"}},
                }
            )
            self.assertTrue(missing["result"]["isError"])
            self.assertIn("SPLUNK_URL", missing["result"]["content"][0]["text"])
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
