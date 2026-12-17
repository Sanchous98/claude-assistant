import json
import unittest
import urllib.parse

from assistant.errors import ConfigError, IntegrationError
from assistant.slack_api import SlackClient
from tests.support import MockHTTPServer, QuietHandler


class SlackHandler(QuietHandler):
    def _send(self, payload):
        raw = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        method = self.path.rsplit("/", 1)[-1]
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8") if length else ""
        form = {k: v[0] for k, v in urllib.parse.parse_qs(body).items()}
        self.server.requests.append(
            {
                "method": method,
                "form": form,
                "auth": self.headers.get("Authorization"),
            }
        )
        if method == "conversations.list":
            if self.server.fail:
                self._send({"ok": False, "error": "missing_scope", "needed": "channels:read"})
                return
            self._send(
                {
                    "ok": True,
                    "channels": [
                        {"id": "C1234567890", "name": "alerts", "is_private": False, "is_member": True},
                        {"id": "C0987654321", "name": "general", "is_private": False, "is_member": False},
                    ],
                    "response_metadata": {"next_cursor": ""},
                }
            )
            return
        if method == "chat.postMessage":
            if self.server.fail_post:
                self._send({"ok": False, "error": "not_in_channel"})
                return
            self._send(
                {
                    "ok": True,
                    "channel": form.get("channel"),
                    "ts": "1730000000.000100",
                }
            )
            return
        self._send({"ok": False, "error": "unknown_method"})


class SlackClientTests(unittest.TestCase):
    def make_server(self):
        fake = MockHTTPServer(SlackHandler)
        fake.server.requests = []
        fake.server.fail = False
        fake.server.fail_post = False
        return fake

    def test_resolve_channel_name_and_post(self):
        with self.make_server() as fake:
            client = SlackClient(token="xoxb-test", api_url=fake.url, default_channel="#alerts")
            result = client.post_message("Hello")
            self.assertTrue(result["ok"])
            self.assertEqual(result["channel"], "C1234567890")
            self.assertEqual(result["ts"], "1730000000.000100")
            self.assertEqual(fake.server.requests[0]["method"], "conversations.list")
            self.assertEqual(fake.server.requests[0]["auth"], "Bearer xoxb-test")
            post = fake.server.requests[1]
            self.assertEqual(post["method"], "chat.postMessage")
            self.assertEqual(post["form"]["channel"], "C1234567890")
            self.assertEqual(post["form"]["text"], "Hello")

    def test_explicit_channel_by_name_and_thread(self):
        with self.make_server() as fake:
            client = SlackClient(token="xoxb-test", api_url=fake.url)
            client.post_message("Thread reply", channel="#general", thread_ts="111.222")
            post = fake.server.requests[-1]
            self.assertEqual(post["form"]["channel"], "C0987654321")
            self.assertEqual(post["form"]["thread_ts"], "111.222")

    def test_direct_channel_id_and_allowed_list(self):
        with self.make_server() as fake:
            client = SlackClient(
                token="xoxb-test",
                api_url=fake.url,
                allowed_channels=["C1234567890"],
            )
            result = client.post_message("Hi", channel="C1234567890")
            self.assertTrue(result["ok"])
            # No conversations.list needed for an ID.
            self.assertEqual([r["method"] for r in fake.server.requests], ["chat.postMessage"])
            with self.assertRaises(IntegrationError):
                client.post_message("Nope", channel="C0987654321")
            client_default = SlackClient(
                token="xoxb-test",
                api_url=fake.url,
                default_channel="#alerts",
                allowed_channels=("#alerts",),
            )
            client_default.post_message("Hi")
            allowed_by_name = SlackClient(
                token="xoxb-test", api_url=fake.url, allowed_channels=("#alerts",), default_channel="C1234567890"
            )
            allowed_by_name.post_message("Hi")

    def test_not_allowed_by_name(self):
        with self.make_server() as fake:
            client = SlackClient(token="xoxb-test", api_url=fake.url, allowed_channels=["general"])
            with self.assertRaises(IntegrationError):
                client.post_message("Hi", channel="#alerts")
            client.post_message("Hi", channel="#general")

    def test_list_channels(self):
        with self.make_server() as fake:
            client = SlackClient(token="xoxb-test", api_url=fake.url)
            channels = client.list_channels(limit=10)
            self.assertEqual([c["name"] for c in channels], ["alerts", "general"])
            self.assertTrue(channels[0]["is_member"])

    def test_errors_and_validation(self):
        with self.make_server() as fake:
            fake.server.fail = True
            client = SlackClient(token="xoxb-test", api_url=fake.url)
            with self.assertRaises(IntegrationError) as ctx:
                client.list_channels()
            self.assertIn("missing_scope", str(ctx.exception))

            fake.server.fail = False
            fake.server.fail_post = True
            with self.assertRaises(IntegrationError):
                client.post_message("Hello", channel="#alerts")

            with self.assertRaises(ValueError):
                client.post_message("   ")
            with self.assertRaises(ValueError):
                client.post_message("No default channel")
            with self.assertRaises(IntegrationError):
                client.post_message("x", channel="#does-not-exist")

        with self.assertRaises(ConfigError):
            SlackClient(token="")


if __name__ == "__main__":
    unittest.main()
