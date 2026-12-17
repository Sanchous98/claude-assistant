"""Sync Slack Web API client for MCP tools (stdlib only).

The async Slack bot uses Slack Bolt/AsyncWebClient; these tools reuse the same
bot token so the agent can post messages to channels/threads and list channels.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .config import env, env_csv
from .errors import ConfigError, IntegrationError

_CHANNEL_ID_RE = re.compile(r"^[CGD][A-Z0-9]{6,}$")


def normalize_channel_name(name: str) -> str:
    value = (name or "").strip()
    if value.startswith("#"):
        return value[1:].strip()
    return value.strip()


class SlackClient:
    def __init__(
        self,
        token: str,
        api_url: str = "https://slack.com/api",
        default_channel: str = "",
        allowed_channels: tuple[str, ...] | list[str] = (),
        timeout: float = 15.0,
    ) -> None:
        self.token = (token or "").strip()
        if not self.token:
            raise ConfigError("SLACK_BOT_TOKEN is not configured")
        self.api_url = (api_url or "https://slack.com/api").rstrip("/")
        self.default_channel = (default_channel or "").strip()
        self.allowed_channels = [self._canonical(item) for item in allowed_channels if str(item).strip()]
        self.timeout = max(1.0, float(timeout))
        self._channels_cache: list[dict[str, Any]] | None = None

    @classmethod
    def from_env(cls) -> "SlackClient":
        return cls(
            token=env("SLACK_BOT_TOKEN"),
            api_url=env("SLACK_API_URL", "https://slack.com/api"),
            default_channel=env("SLACK_DEFAULT_CHANNEL"),
            allowed_channels=env_csv("SLACK_ALLOWED_CHANNELS"),
        )

    @staticmethod
    def _canonical(value: str) -> str:
        value = str(value).strip()
        if value.startswith("#"):
            return value[1:].strip().lower()
        return value.lower()

    def _call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.api_url}/{method}"
        data = urllib.parse.urlencode(
            {k: v for k, v in (params or {}).items() if v is not None}
        ).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
                "User-Agent": "claude-assistant/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            raise IntegrationError(f"Slack HTTP {exc.code}: {raw[:500]}") from exc
        except urllib.error.URLError as exc:
            raise IntegrationError(f"Cannot connect to Slack API: {exc.reason}") from exc
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise IntegrationError(f"Slack returned non-JSON response: {raw[:500]}") from exc
        if not isinstance(parsed, dict):
            raise IntegrationError("Unexpected Slack API response")
        if not parsed.get("ok"):
            error = parsed.get("error") or "unknown_error"
            needed = parsed.get("needed")
            detail = str(error) + (f" (needed: {needed})" if needed else "")
            raise IntegrationError(f"Slack API error: {detail}")
        return parsed

    def list_channels(self, limit: int = 200) -> list[dict[str, Any]]:
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 200
        limit = max(1, min(limit, 1000))
        channels: list[dict[str, Any]] = []
        cursor: str | None = None
        while len(channels) < limit:
            params: dict[str, Any] = {
                "types": "public_channel,private_channel",
                "exclude_archived": "true",
                "limit": str(min(200, limit - len(channels))),
            }
            if cursor:
                params["cursor"] = cursor
            payload = self._call("conversations.list", params)
            for item in payload.get("channels") or []:
                if isinstance(item, dict):
                    channels.append(item)
            cursor = (payload.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        self._channels_cache = channels
        result = []
        for item in channels[:limit]:
            result.append(
                {
                    "id": item.get("id"),
                    "name": item.get("name"),
                    "is_private": bool(item.get("is_private")),
                    "is_member": bool(item.get("is_member")),
                }
            )
        result.sort(key=lambda c: (c.get("name") or ""))
        return result

    def resolve_channel(self, channel: str | None = None) -> str:
        raw = (channel or "").strip() or self.default_channel
        if not raw:
            raise ValueError(
                "channel is required (or set SLACK_DEFAULT_CHANNEL)"
            )
        if _CHANNEL_ID_RE.match(raw):
            channel_id = raw
            channel_name = ""
            if self.allowed_channels and any(
                not re.match(r"^[cgd][a-z0-9]{6,}$", entry) for entry in self.allowed_channels
            ):
                # An allowlist may contain channel names; resolve ID -> name.
                channels = self._channels_cache or self.list_channels(limit=1000)
                for item in channels:
                    if str(item.get("id")) == channel_id:
                        channel_name = str(item.get("name") or "")
                        break
        else:
            name = normalize_channel_name(raw)
            channels = self._channels_cache or self.list_channels(limit=1000)
            match = None
            for item in channels:
                if str(item.get("name", "")).lower() == name.lower():
                    match = item
                    break
            if match is None:
                raise IntegrationError(
                    f"Slack channel '{raw}' not found. Invite the bot to the channel "
                    "or use a channel ID."
                )
            channel_id = str(match.get("id"))
            channel_name = str(match.get("name") or "")
        if self.allowed_channels:
            allowed = set(self.allowed_channels)
            if channel_id.lower() not in allowed and (not channel_name or channel_name.lower() not in allowed):
                raise IntegrationError(
                    f"Posting to Slack channel '{raw}' is not allowed by SLACK_ALLOWED_CHANNELS"
                )
        return channel_id

    def post_message(
        self,
        text: str,
        channel: str | None = None,
        thread_ts: str | None = None,
    ) -> dict[str, Any]:
        text = str(text or "")
        if not text.strip():
            raise ValueError("text must not be empty")
        channel_id = self.resolve_channel(channel)
        params: dict[str, Any] = {"channel": channel_id, "text": text}
        if thread_ts:
            params["thread_ts"] = str(thread_ts)
        payload = self._call("chat.postMessage", params)
        return {
            "ok": True,
            "channel": payload.get("channel", channel_id),
            "ts": payload.get("ts"),
        }
