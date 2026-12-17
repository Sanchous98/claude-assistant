import base64
import json
import time
import unittest
import urllib.parse

from assistant.errors import ConfigError, IntegrationError
from assistant.splunk import SplunkClient, normalize_spl
from tests.support import MockHTTPServer, QuietHandler


class SplunkHandler(QuietHandler):
    def _read_form(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8") if length else ""
        return urllib.parse.parse_qs(body)

    def _send(self, status, payload):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        form = self._read_form()
        self.server.requests.append(
            {
                "method": "POST",
                "path": self.path,
                "form": {k: v[0] for k, v in form.items()},
                "auth": self.headers.get("Authorization"),
            }
        )
        if self.path.startswith("/services/search/jobs"):
            self._send(200, {"sid": "sid-123"})
        else:
            self._send(404, {"messages": [{"type": "ERROR", "text": "not found"}]})

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        self.server.requests.append(
            {
                "method": "GET",
                "path": self.path,
                "auth": self.headers.get("Authorization"),
            }
        )
        if parsed.path == "/services/search/jobs/sid-123":
            # Return configured sequence of states, last state repeats.
            index = min(self.server.poll_count, len(self.server.states) - 1)
            state = self.server.states[index]
            self.server.poll_count += 1
            self._send(200, {"entry": [{"content": {"dispatchState": state, "isDone": state == "DONE"}}]})
        elif parsed.path == "/services/search/jobs/sid-123/results":
            self.server.results_query = parsed.query
            self._send(
                200,
                {
                    "results": [{"_raw": "err1", "_time": "2026-12-17T00:00:00Z"}, {"_raw": "err2"}],
                    "messages": [],
                },
            )
        elif parsed.path == "/services/search/jobs/fail-123":
            self._send(200, {"entry": [{"content": {"dispatchState": "DONE"}}]})
        else:
            self._send(404, {"messages": [{"type": "ERROR", "text": "not found"}]})

    def do_DELETE(self):
        self.server.requests.append({"method": "DELETE", "path": self.path})
        self.send_response(200)
        self.end_headers()


class SplunkClientTests(unittest.TestCase):
    def make_server(self):
        server = MockHTTPServer(SplunkHandler)
        handler_server = server.server
        handler_server.requests = []
        handler_server.poll_count = 0
        handler_server.states = ["RUNNING", "DONE"]
        handler_server.results_query = ""
        return server

    def test_search_job_poll_and_results(self):
        with self.make_server() as fake:
            server = fake.server
            client = SplunkClient(
                fake.url, token="tok-123", timeout=5, poll_interval=0.01
            )
            result = client.search("index=main level=ERROR", earliest="-1h", latest="now", max_results=5)
            self.assertEqual(result["sid"], "sid-123")
            self.assertEqual(result["query"], "search index=main level=ERROR")
            self.assertEqual(result["result_count"], 2)
            self.assertEqual(result["results"][0]["_raw"], "err1")
            self.assertIn("count=5", server.results_query)

            post = server.requests[0]
            self.assertEqual(post["path"], "/services/search/jobs?output_mode=json")
            self.assertEqual(post["auth"], "Bearer tok-123")
            self.assertEqual(post["form"]["search"], "search index=main level=ERROR")
            self.assertEqual(post["form"]["earliest_time"], "-1h")
            self.assertEqual(post["form"]["latest_time"], "now")
            self.assertEqual(server.poll_count, 2)

    def test_existing_search_prefix_and_generating_command_preserved(self):
        self.assertEqual(normalize_spl("search index=main"), "search index=main")
        self.assertEqual(normalize_spl("| makeresults | head 1"), "| makeresults | head 1")
        self.assertEqual(normalize_spl("from index=main"), "from index=main")
        self.assertEqual(normalize_spl("index=main | stats count"), "search index=main | stats count")

    def test_destructive_queries_blocked(self):
        for query in [
            "index=main | delete",
            "index=main | outputlookup hacked.csv",
            "index=main | collect index=evil",
            "index=main | sendalert foo",
            "index=main | script python evil.py",
        ]:
            with self.assertRaises(ValueError):
                normalize_spl(query)
        with self.assertRaises(ValueError):
            normalize_spl("   ")

    def test_basic_auth_fallback(self):
        with self.make_server() as fake:
            client = SplunkClient(fake.url, username="admin", password="secret", poll_interval=0.01)
            client.search("index=main")
            auth = fake.server.requests[0]["auth"]
            expected = "Basic " + base64.b64encode(b"admin:secret").decode()
            self.assertEqual(auth, expected)

    def test_failed_job_and_http_error(self):
        with self.make_server() as fake:
            fake.server.states = ["FAILED"]
            fake.server.states = ["FAILED"]
            # Make states list contain FAILED at index 0.
            client = SplunkClient(fake.url, token="tok", timeout=2, poll_interval=0.01)
            with self.assertRaises(IntegrationError):
                client.search("index=main")

        # HTTP error on results endpoint
        with self.make_server() as fake:
            fake.server.states = ["DONE"]
            original = fake.server.RequestHandlerClass.do_GET

            class ErrorHandler(SplunkHandler):
                def do_GET(self):
                    if self.path.startswith("/services/search/jobs/sid-123/results"):
                        self._send(403, {"messages": [{"type": "ERROR", "text": "Forbidden"}]})
                        return
                    super().do_GET()

            fake.server.RequestHandlerClass = ErrorHandler
            client = SplunkClient(fake.url, token="tok", poll_interval=0.01)
            with self.assertRaises(IntegrationError) as ctx:
                client.search("index=main")
            self.assertIn("Forbidden", str(ctx.exception))

    def test_timeout_cancels_job(self):
        with self.make_server() as fake:
            fake.server.states = ["RUNNING"]
            client = SplunkClient(fake.url, token="tok", timeout=0.15, poll_interval=0.02)
            started = time.monotonic()
            with self.assertRaises(IntegrationError) as ctx:
                client.search("index=main")
            self.assertIn("did not finish", str(ctx.exception))
            self.assertLess(time.monotonic() - started, 2.0)
            self.assertTrue(any(r["method"] == "DELETE" for r in fake.server.requests))

    def test_config_validation(self):
        with self.assertRaises(ConfigError):
            SplunkClient("", token="x")
        with self.assertRaises(ConfigError):
            SplunkClient("https://splunk.example.com:8089")


if __name__ == "__main__":
    unittest.main()
