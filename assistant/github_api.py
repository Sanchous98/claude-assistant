"""GitHub issue creation via the REST API (stdlib only)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Iterable

from .config import env, env_float
from .errors import ConfigError, IntegrationError


def parse_repo(value: str) -> tuple[str, str]:
    raw = (value or "").strip()
    if raw.startswith("https://github.com/"):
        raw = raw[len("https://github.com/") :]
    if raw.endswith(".git"):
        raw = raw[:-4]
    parts = [part for part in raw.strip("/").split("/") if part]
    if len(parts) != 2 or any(part in {".", ".."} for part in parts):
        raise ValueError("Repository must be in 'owner/repo' format")
    owner, repo = parts
    if not all(ch.isalnum() or ch in "-_." for ch in owner + repo):
        raise ValueError("Invalid repository name")
    return owner, repo


class GitHubClient:
    def __init__(
        self,
        token: str,
        default_repo: str = "",
        api_url: str = "https://api.github.com",
        timeout: float = 30.0,
    ) -> None:
        self.token = (token or "").strip()
        self.default_repo = (default_repo or "").strip()
        self.api_url = (api_url or "https://api.github.com").strip().rstrip("/")
        self.timeout = max(1.0, float(timeout))

    @classmethod
    def from_env(cls) -> "GitHubClient":
        return cls(
            token=env("GITHUB_TOKEN") or env("GH_TOKEN"),
            default_repo=env("GITHUB_DEFAULT_REPO"),
            api_url=env("GITHUB_API_URL", "https://api.github.com"),
            timeout=env_float("GITHUB_TIMEOUT", 30.0),
        )

    def create_issue(
        self,
        title: str,
        body: str = "",
        repo: str | None = None,
        labels: Iterable[str] | None = None,
        assignees: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        if not self.token:
            raise ConfigError("GITHUB_TOKEN is not configured")
        title = str(title or "").strip()
        if not title:
            raise ValueError("title must not be empty")
        repo_value = (repo or self.default_repo or "").strip()
        if not repo_value:
            raise ConfigError(
                "GITHUB_DEFAULT_REPO is not configured (pass repo='owner/repo' or set the env variable)"
            )
        owner, name = parse_repo(repo_value)
        payload: dict[str, Any] = {"title": title, "body": str(body or "")}
        if labels:
            clean_labels = [str(label).strip() for label in labels if str(label).strip()]
            if clean_labels:
                payload["labels"] = clean_labels
        if assignees:
            clean_assignees = [str(user).strip() for user in assignees if str(user).strip()]
            if clean_assignees:
                payload["assignees"] = clean_assignees

        url = f"{self.api_url}/repos/{owner}/{name}/issues"
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "User-Agent": "claude-assistant/1.0",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            detail = raw[:1000]
            try:
                error_data = json.loads(raw)
                if isinstance(error_data, dict) and error_data.get("message"):
                    detail = f"{error_data.get('message')}"
                    if error_data.get("errors"):
                        detail += f" ({error_data.get('errors')})"
            except (json.JSONDecodeError, ValueError):
                pass
            raise IntegrationError(f"GitHub HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise IntegrationError(f"Cannot connect to GitHub API: {exc.reason}") from exc
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise IntegrationError(f"GitHub returned non-JSON response: {raw[:500]}") from exc
        if not isinstance(parsed, dict):
            raise IntegrationError("Unexpected GitHub API response")
        return {
            "number": parsed.get("number"),
            "title": parsed.get("title", title),
            "state": parsed.get("state"),
            "html_url": parsed.get("html_url"),
            "repository": f"{owner}/{name}",
        }
