"""Minimal Splunk Enterprise REST API client used by the splunk_search MCP tool.

Uses the official search jobs API:
  POST /services/search/jobs          -> create async search job
  GET  /services/search/jobs/<sid>    -> poll dispatch state
  GET  /services/search/jobs/<sid>/results -> fetch results

Designed for Splunk Enterprise management port (usually 8089) with a bearer
token (Settings -> Tokens) or optional basic auth.
"""

from __future__ import annotations

import base64
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .config import env, env_bool, env_float
from .errors import ConfigError, IntegrationError

# Commands that mutate Splunk data/config or execute code on the search head.
_FORBIDDEN_SPL = re.compile(
    r"(?i)\|\s*(delete|outputlookup|collect|sendalert|script|runshellscript|"
    r"outputcsv|outputtext|outputlookup|dbxquery)\b"
)

_DONE_STATES = {"DONE", "COMPLETED"}
_FAILED_STATES = {"FAILED", "INTERNAL_CANCEL", "USER_CANCEL", "CANCELLED"}


def normalize_spl(query: str) -> str:
    query = str(query).strip()
    if not query:
        raise ValueError("query must not be empty")
    if _FORBIDDEN_SPL.search(query):
        raise ValueError(
            "Refusing to run a potentially destructive Splunk command "
            "(delete/outputlookup/collect/sendalert/script/outputcsv/...)."
        )
    if not re.match(r"(?i)^(search\b|\||from\b)", query):
        query = "search " + query
    return query


def _messages_from(data: Any) -> list[str]:
    messages: list[str] = []
    if isinstance(data, dict):
        for msg in data.get("messages") or []:
            if isinstance(msg, dict):
                text = msg.get("text") or msg.get("message")
                if text:
                    messages.append(str(text))
            elif msg:
                messages.append(str(msg))
        for entry in data.get("entry") or []:
            if isinstance(entry, dict):
                content = entry.get("content") or {}
                if isinstance(content, dict):
                    for msg in content.get("messages") or []:
                        if isinstance(msg, dict) and msg.get("text"):
                            messages.append(str(msg["text"]))
    return messages


class SplunkClient:
    def __init__(
        self,
        base_url: str,
        token: str = "",
        username: str = "",
        password: str = "",
        verify_ssl: bool = True,
        timeout: float = 120.0,
        poll_interval: float = 0.5,
    ) -> None:
        base_url = (base_url or "").strip().rstrip("/")
        if not base_url:
            raise ConfigError("SPLUNK_URL is not configured")
        if not (token or (username and password)):
            raise ConfigError(
                "Splunk credentials are not configured: set SPLUNK_TOKEN "
                "(or SPLUNK_USERNAME and SPLUNK_PASSWORD)"
            )
        if not base_url.lower().startswith(("http://", "https://")):
            base_url = "https://" + base_url
        self.base_url = base_url
        self.token = token.strip()
        self.username = username.strip()
        self.password = password
        self.verify_ssl = verify_ssl
        self.timeout = max(1.0, float(timeout))
        self.poll_interval = max(0.01, float(poll_interval))
        self._opener = self._build_opener()

    @classmethod
    def from_env(cls) -> "SplunkClient":
        return cls(
            base_url=env("SPLUNK_URL"),
            token=env("SPLUNK_TOKEN"),
            username=env("SPLUNK_USERNAME"),
            password=env("SPLUNK_PASSWORD"),
            verify_ssl=env_bool("SPLUNK_VERIFY_SSL", True),
            timeout=env_float("SPLUNK_TIMEOUT", 120.0),
        )

    def _build_opener(self) -> urllib.request.OpenerDirector:
        if self.verify_ssl:
            return urllib.request.build_opener()
        context = ssl._create_unverified_context()
        return urllib.request.build_opener(urllib.request.HTTPSHandler(context=context))

    def _auth_header(self) -> str:
        if self.token:
            return f"Bearer {self.token}"
        raw = f"{self.username}:{self.password}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")

    def _request_json(
        self,
        method: str,
        path: str,
        form: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        url = self.base_url + path
        headers = {
            "Authorization": self._auth_header(),
            "Accept": "application/json",
            "User-Agent": "claude-assistant/1.0",
        }
        data: bytes | None = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
                status = getattr(response, "status", 200)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            detail = body[:1000]
            try:
                parsed = json.loads(body)
                messages = _messages_from(parsed)
                if messages:
                    detail = "; ".join(messages)
            except (json.JSONDecodeError, ValueError):
                pass
            raise IntegrationError(f"Splunk HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise IntegrationError(f"Cannot connect to Splunk at {self.base_url}: {exc.reason}") from exc
        except TimeoutError as exc:
            raise IntegrationError("Splunk request timed out") from exc
        if not body.strip():
            return status, {}
        try:
            return status, json.loads(body)
        except json.JSONDecodeError as exc:
            raise IntegrationError(f"Splunk returned non-JSON response: {body[:500]}") from exc

    def search(
        self,
        query: str,
        earliest: str = "-24h",
        latest: str = "now",
        max_results: int = 20,
    ) -> dict[str, Any]:
        spl = normalize_spl(query)
        try:
            max_results = int(max_results)
        except (TypeError, ValueError) as exc:
            raise ValueError("max_results must be an integer") from exc
        max_results = max(1, min(max_results, 500))
        earliest = str(earliest or "-24h")
        latest = str(latest or "now")

        _, created = self._request_json(
            "POST",
            "/services/search/jobs?output_mode=json",
            {
                "search": spl,
                "earliest_time": earliest,
                "latest_time": latest,
                "exec_mode": "normal",
            },
        )
        sid = self._extract_sid(created)
        if not sid:
            raise IntegrationError(f"Splunk did not return a search job id: {str(created)[:300]}")

        deadline = time.monotonic() + self.timeout
        escaped_sid = urllib.parse.quote(sid, safe="")
        while True:
            _, job = self._request_json(
                "GET", f"/services/search/jobs/{escaped_sid}?output_mode=json"
            )
            state, is_done, is_failed, job_messages = self._job_state(job)
            if is_failed or state in _FAILED_STATES:
                detail = "; ".join(job_messages) or f"dispatchState={state}"
                raise IntegrationError(f"Splunk search failed: {detail}")
            if is_done or state in _DONE_STATES:
                break
            if time.monotonic() >= deadline:
                self._cancel_job(escaped_sid)
                raise IntegrationError(
                    f"Splunk search did not finish within {self.timeout:.0f}s "
                    f"(job {sid}, state {state or 'unknown'})"
                )
            time.sleep(self.poll_interval)

        _, results_payload = self._request_json(
            "GET",
            f"/services/search/jobs/{escaped_sid}/results?output_mode=json&count={max_results}",
        )
        results = results_payload.get("results") if isinstance(results_payload, dict) else None
        if not isinstance(results, list):
            results = []
        results = results[:max_results]
        messages = _messages_from(results_payload)
        output: dict[str, Any] = {
            "sid": sid,
            "query": spl,
            "earliest_time": earliest,
            "latest_time": latest,
            "result_count": len(results),
            "results": results,
        }
        if messages:
            output["messages"] = messages
        return output

    @staticmethod
    def _extract_sid(payload: Any) -> str | None:
        if not isinstance(payload, dict):
            return None
        sid = payload.get("sid")
        if isinstance(sid, str) and sid:
            return sid
        entry = payload.get("entry")
        if isinstance(entry, list) and entry:
            first = entry[0]
            if isinstance(first, dict):
                content = first.get("content")
                if isinstance(content, dict) and isinstance(content.get("sid"), str):
                    return content["sid"]
                if isinstance(first.get("name"), str):
                    return first["name"]
        return None

    @staticmethod
    def _job_state(payload: Any) -> tuple[str, bool, bool, list[str]]:
        if not isinstance(payload, dict):
            return "", False, False, []
        entry = payload.get("entry")
        content: dict[str, Any] = {}
        if isinstance(entry, list) and entry and isinstance(entry[0], dict):
            maybe = entry[0].get("content")
            if isinstance(maybe, dict):
                content = maybe
        state = str(content.get("dispatchState") or "").upper()
        is_done = bool(content.get("isDone")) or bool(content.get("done"))
        is_failed = bool(content.get("isFailed"))
        messages = _messages_from(payload)
        if content.get("messages"):
            for msg in content.get("messages") or []:
                if isinstance(msg, dict) and msg.get("text"):
                    messages.append(str(msg["text"]))
        return state, is_done, is_failed, messages

    def _cancel_job(self, escaped_sid: str) -> None:
        try:
            request = urllib.request.Request(
                self.base_url + f"/services/search/jobs/{escaped_sid}",
                headers={
                    "Authorization": self._auth_header(),
                    "User-Agent": "claude-assistant/1.0",
                },
                method="DELETE",
            )
            with self._opener.open(request, timeout=5):
                pass
        except Exception:
            pass
