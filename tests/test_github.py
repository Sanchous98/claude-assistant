import json
import unittest

from assistant.errors import ConfigError, IntegrationError
from assistant.github_api import GitHubClient, parse_repo
from tests.support import MockHTTPServer, QuietHandler


class GitHubHandler(QuietHandler):
    def _send(self, status, payload):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8") if length else "{}"
        self.server.requests.append(
            {
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "json": json.loads(body),
            }
        )
        if self.server.fail_status:
            self._send(self.server.fail_status, {"message": "Validation Failed", "errors": [{"code": "missing"}]})
            return
        payload = json.loads(body)
        self._send(
            201,
            {
                "number": 42,
                "title": payload.get("title"),
                "state": "open",
                "html_url": "https://github.com/owner/repo/issues/42",
            },
        )


class GitHubClientTests(unittest.TestCase):
    def make_server(self, fail_status=0):
        fake = MockHTTPServer(GitHubHandler)
        fake.server.requests = []
        fake.server.fail_status = fail_status
        return fake

    def test_create_issue_default_repo(self):
        with self.make_server() as fake:
            client = GitHubClient(
                token="ghp_test",
                default_repo="owner/repo",
                api_url=fake.url,
            )
            issue = client.create_issue(
                title="Bug in deploy",
                body="Steps...",
                labels=["bug", "ops"],
                assignees=["alice"],
            )
            self.assertEqual(issue["number"], 42)
            self.assertEqual(issue["html_url"], "https://github.com/owner/repo/issues/42")
            self.assertEqual(issue["repository"], "owner/repo")
            req = fake.server.requests[0]
            self.assertEqual(req["path"], "/repos/owner/repo/issues")
            self.assertEqual(req["headers"]["authorization"], "Bearer ghp_test")
            self.assertIn("application/vnd.github+json", req["headers"]["accept"])
            self.assertEqual(
                req["json"],
                {
                    "title": "Bug in deploy",
                    "body": "Steps...",
                    "labels": ["bug", "ops"],
                    "assignees": ["alice"],
                },
            )

    def test_explicit_repo_and_no_optional_fields(self):
        with self.make_server() as fake:
            client = GitHubClient(token="tok", api_url=fake.url)
            issue = client.create_issue("Title", repo="other/project")
            self.assertEqual(issue["repository"], "other/project")
            self.assertEqual(fake.server.requests[0]["path"], "/repos/other/project/issues")
            self.assertEqual(fake.server.requests[0]["json"], {"title": "Title", "body": ""})

    def test_http_error(self):
        with self.make_server(fail_status=422) as fake:
            client = GitHubClient(token="tok", default_repo="owner/repo", api_url=fake.url)
            with self.assertRaises(IntegrationError) as ctx:
                client.create_issue("Title")
            self.assertIn("422", str(ctx.exception))
            self.assertIn("Validation Failed", str(ctx.exception))

    def test_validation(self):
        client = GitHubClient(token="tok", default_repo="owner/repo")
        with self.assertRaises(ValueError):
            client.create_issue("   ")
        with self.assertRaises(ValueError):
            client.create_issue("Title", repo="bad repo name with spaces")
        with self.assertRaises(ConfigError):
            GitHubClient(token="", default_repo="owner/repo").create_issue("Title")
        with self.assertRaises(ConfigError):
            GitHubClient(token="tok").create_issue("Title")
        self.assertEqual(parse_repo("https://github.com/owner/repo.git"), ("owner", "repo"))
        with self.assertRaises(ValueError):
            parse_repo("just-one")


if __name__ == "__main__":
    unittest.main()
