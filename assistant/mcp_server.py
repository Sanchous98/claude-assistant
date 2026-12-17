"""MCP stdio server exposing ops tools to Claude.

Implements the MCP JSON-RPC stdio transport (newline-delimited JSON) with the
standard library only, so it works both for the Slack bot (via Claude Agent SDK
``mcp_servers`` config) and for Claude Code CLI / cron runs (via .mcp.json).

Tools:
  slack_post_message / slack_list_channels
  splunk_search
  github_create_issue
  memory_save_note / memory_search_notes / memory_read_note /
  memory_list_notes / memory_delete_note
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from typing import Any, Callable

from . import __version__
from .github_api import GitHubClient
from .memory import MemoryStore
from .slack_api import SlackClient
from .splunk import SplunkClient

DEFAULT_PROTOCOL_VERSION = "2025-06-18"

ToolHandler = Callable[[dict[str, Any]], Any]


def _object_schema(
    properties: dict[str, Any], required: list[str] | None = None
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


def _require(args: dict[str, Any], name: str) -> Any:
    if name not in args or args[name] is None:
        raise ValueError(f"Missing required argument: {name}")
    return args[name]


def _require_str(args: dict[str, Any], name: str) -> str:
    value = _require(args, name)
    if not isinstance(value, str):
        raise ValueError(f"Argument '{name}' must be a string")
    return value


def _optional_str_list(args: dict[str, Any], name: str) -> list[str] | None:
    value = args.get(name)
    if value is None:
        return None
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, list):
        return [str(item) for item in value]
    raise ValueError(f"Argument '{name}' must be a list of strings")


# --------------------------------------------------------------------- handlers
def tool_slack_post_message(args: dict[str, Any]) -> dict[str, Any]:
    text = _require_str(args, "text")
    channel = args.get("channel")
    if channel is not None and not isinstance(channel, str):
        raise ValueError("Argument 'channel' must be a string")
    thread_ts = args.get("thread_ts")
    if thread_ts is not None and not isinstance(thread_ts, str):
        raise ValueError("Argument 'thread_ts' must be a string")
    client = SlackClient.from_env()
    return client.post_message(text=text, channel=channel, thread_ts=thread_ts)


def tool_slack_list_channels(args: dict[str, Any]) -> list[dict[str, Any]]:
    limit = args.get("limit", 200)
    client = SlackClient.from_env()
    return client.list_channels(limit=int(limit))


def tool_splunk_search(args: dict[str, Any]) -> dict[str, Any]:
    query = _require_str(args, "query")
    earliest = str(args.get("earliest") or "-24h")
    latest = str(args.get("latest") or "now")
    max_results = args.get("max_results", 20)
    client = SplunkClient.from_env()
    return client.search(query=query, earliest=earliest, latest=latest, max_results=int(max_results))


def tool_github_create_issue(args: dict[str, Any]) -> dict[str, Any]:
    title = _require_str(args, "title")
    body = args.get("body") or ""
    if not isinstance(body, str):
        raise ValueError("Argument 'body' must be a string")
    repo = args.get("repo")
    if repo is not None and not isinstance(repo, str):
        raise ValueError("Argument 'repo' must be a string")
    labels = _optional_str_list(args, "labels")
    assignees = _optional_str_list(args, "assignees")
    client = GitHubClient.from_env()
    return client.create_issue(
        title=title, body=body, repo=repo, labels=labels, assignees=assignees
    )


def tool_memory_save_note(args: dict[str, Any]) -> dict[str, Any]:
    title = _require_str(args, "title")
    content = _require_str(args, "content")
    tags = _optional_str_list(args, "tags")
    note_id = args.get("id")
    if note_id is not None and not isinstance(note_id, str):
        raise ValueError("Argument 'id' must be a string")
    store = MemoryStore.from_env()
    return store.save(title=title, content=content, tags=tags, note_id=note_id)


def tool_memory_search_notes(args: dict[str, Any]) -> dict[str, Any]:
    query = _require_str(args, "query")
    limit = int(args.get("limit", 10))
    store = MemoryStore.from_env()
    return {"query": query, "results": store.search(query, limit=limit)}


def tool_memory_read_note(args: dict[str, Any]) -> dict[str, Any]:
    note_id = _require_str(args, "id")
    store = MemoryStore.from_env()
    note = store.read(note_id)
    if note is None:
        raise ValueError(f"Note not found: {note_id}")
    return note


def tool_memory_list_notes(args: dict[str, Any]) -> dict[str, Any]:
    limit = int(args.get("limit", 50))
    tag = args.get("tag")
    store = MemoryStore.from_env()
    return {"notes": store.list(limit=limit, tag=str(tag) if tag else None)}


def tool_memory_delete_note(args: dict[str, Any]) -> dict[str, Any]:
    note_id = _require_str(args, "id")
    store = MemoryStore.from_env()
    deleted = store.delete(note_id)
    if not deleted:
        raise ValueError(f"Note not found: {note_id}")
    return {"deleted": True, "id": note_id}


TOOLS: list[dict[str, Any]] = [
    {
        "name": "slack_post_message",
        "description": (
            "Post a message to a Slack channel or thread using the bot token. "
            "Use this for proactive reports/notifications and cron task results; "
            "replies inside a Slack conversation are sent automatically. "
            "'channel' can be a channel name ('#alerts', 'alerts') or a channel ID; "
            "it defaults to SLACK_DEFAULT_CHANNEL. 'thread_ts' replies in a thread."
        ),
        "inputSchema": _object_schema(
            {
                "text": {"type": "string", "description": "Message text (Slack mrkdwn allowed)."},
                "channel": {
                    "type": "string",
                    "description": "Channel name (#name or name) or ID. Defaults to SLACK_DEFAULT_CHANNEL.",
                },
                "thread_ts": {
                    "type": "string",
                    "description": "Optional parent message ts to reply in a thread.",
                },
            },
            ["text"],
        ),
        "handler": tool_slack_post_message,
    },
    {
        "name": "slack_list_channels",
        "description": "List public/private Slack channels visible to the bot (id, name, is_private, is_member).",
        "inputSchema": _object_schema(
            {
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of channels to return (1-1000, default 200).",
                    "minimum": 1,
                    "maximum": 1000,
                }
            }
        ),
        "handler": tool_slack_list_channels,
    },
    {
        "name": "splunk_search",
        "description": (
            "Search Splunk Enterprise logs with an SPL query and return results as JSON. "
            "Example: query='index=main level=ERROR sourcetype=app' earliest='-1h'. "
            "A leading 'search ' is added automatically unless the query starts with "
            "'search ', '|' or 'from'. Only read-only searches are allowed; destructive "
            "commands such as delete/outputlookup/collect/script are refused."
        ),
        "inputSchema": _object_schema(
            {
                "query": {
                    "type": "string",
                    "description": "SPL query, e.g. 'index=main level=ERROR | stats count by host'.",
                },
                "earliest": {
                    "type": "string",
                    "description": "Earliest time, e.g. '-24h', '-7d', or ISO timestamp. Default '-24h'.",
                },
                "latest": {
                    "type": "string",
                    "description": "Latest time, e.g. 'now' or ISO timestamp. Default 'now'.",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum events/results to return (1-500, default 20).",
                    "minimum": 1,
                    "maximum": 500,
                },
            },
            ["query"],
        ),
        "handler": tool_splunk_search,
    },
    {
        "name": "github_create_issue",
        "description": (
            "Create a GitHub issue in the configured repository (GITHUB_DEFAULT_REPO) "
            "or an explicit 'owner/repo'. Returns the issue number and html_url. "
            "Use it when the user asks to open/fill an issue; summarize symptoms, "
            "expected/actual behavior and relevant logs/links in the body."
        ),
        "inputSchema": _object_schema(
            {
                "title": {"type": "string", "description": "Issue title."},
                "body": {"type": "string", "description": "Issue body (Markdown)."},
                "repo": {
                    "type": "string",
                    "description": "Optional 'owner/repo' override; defaults to GITHUB_DEFAULT_REPO.",
                },
                "labels": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional label names.",
                },
                "assignees": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional GitHub usernames to assign.",
                },
            },
            ["title"],
        ),
        "handler": tool_github_create_issue,
    },
    {
        "name": "memory_save_note",
        "description": (
            "Save or update a durable note in persistent memory (markdown file in MEMORY_DIR). "
            "Use it to remember project facts, decisions, incidents, contacts, useful queries "
            "and recurring task results. Saving with the same title updates the existing note."
        ),
        "inputSchema": _object_schema(
            {
                "title": {"type": "string", "description": "Short note title."},
                "content": {"type": "string", "description": "Note body (Markdown)."},
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional tags.",
                },
                "id": {
                    "type": "string",
                    "description": "Optional explicit note id (lowercase latin, digits, . _ -).",
                },
            },
            ["title", "content"],
        ),
        "handler": tool_memory_save_note,
    },
    {
        "name": "memory_search_notes",
        "description": "Search persistent memory notes by keyword (title, tags and body) and return snippets.",
        "inputSchema": _object_schema(
            {
                "query": {"type": "string", "description": "Search query."},
                "limit": {
                    "type": "integer",
                    "description": "Maximum results (1-50, default 10).",
                    "minimum": 1,
                    "maximum": 50,
                },
            },
            ["query"],
        ),
        "handler": tool_memory_search_notes,
    },
    {
        "name": "memory_read_note",
        "description": "Read a full persistent memory note by its id.",
        "inputSchema": _object_schema(
            {"id": {"type": "string", "description": "Note id."}}, ["id"]
        ),
        "handler": tool_memory_read_note,
    },
    {
        "name": "memory_list_notes",
        "description": "List persistent memory note summaries, newest first, optionally filtered by tag.",
        "inputSchema": _object_schema(
            {
                "limit": {
                    "type": "integer",
                    "description": "Maximum notes (1-200, default 50).",
                    "minimum": 1,
                    "maximum": 200,
                },
                "tag": {"type": "string", "description": "Optional tag filter."},
            }
        ),
        "handler": tool_memory_list_notes,
    },
    {
        "name": "memory_delete_note",
        "description": "Delete a persistent memory note by id.",
        "inputSchema": _object_schema(
            {"id": {"type": "string", "description": "Note id."}}, ["id"]
        ),
        "handler": tool_memory_delete_note,
    },
]

# Separate MCP servers are exposed from the same implementation:
#   ops-mcp     (profile "ops")    -> Slack, GitHub issues, persistent memory
#   splunk-mcp  (profile "splunk") -> Splunk Enterprise log search
# Keeping Splunk in its own server makes config/mcp.json explicit and avoids
# exposing duplicate tool names.
PROFILES: dict[str, list[str]] = {
    "ops": [tool["name"] for tool in TOOLS if tool["name"] != "splunk_search"],
    "splunk": ["splunk_search"],
}

PROFILE_INFO: dict[str, dict[str, str]] = {
    "ops": {
        "server_name": "claude-assistant-ops",
        "instructions": (
            "Ops tools for the development assistant: Slack messages, GitHub issues and "
            "persistent notes. Splunk Enterprise search is provided by the separate 'splunk' "
            "MCP server (splunk_search). Project source is mounted at /workspace/project "
            "(read-only); put scripts in /workspace/work."
        ),
    },
    "splunk": {
        "server_name": "claude-assistant-splunk",
        "instructions": (
            "Splunk Enterprise log search tools (splunk_search). Read-only queries only; "
            "project source is mounted at /workspace/project (read-only); put scripts in "
            "/workspace/work."
        ),
    },
}


def _profile(profile: str) -> str:
    if profile not in PROFILES:
        raise ValueError(f"Unknown MCP profile: {profile}")
    return profile


def _tools_by_name(profile: str) -> dict[str, dict[str, Any]]:
    profile = _profile(profile)
    names = set(PROFILES[profile])
    return {tool["name"]: tool for tool in TOOLS if tool["name"] in names}


def list_tools(profile: str = "ops") -> list[dict[str, Any]]:
    tools = _tools_by_name(profile).values()
    return [
        {
            "name": tool["name"],
            "description": tool["description"],
            "inputSchema": tool["inputSchema"],
        }
        for tool in tools
    ]


def call_tool(name: str, arguments: Any, profile: str = "ops") -> dict[str, Any]:
    tool = _tools_by_name(profile).get(name)
    if tool is None:
        return {
            "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
            "isError": True,
        }
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return {
            "content": [{"type": "text", "text": "Tool arguments must be a JSON object"}],
            "isError": True,
        }
    try:
        result = tool["handler"](arguments)
    except Exception as exc:  # noqa: BLE001 - report tool errors to Claude as isError
        traceback.print_exc(file=sys.stderr)
        return {
            "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
            "isError": True,
        }
    if isinstance(result, str):
        text = result
    else:
        text = json.dumps(result, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": text}], "isError": False}


def handle_message(message: Any, profile: str = "ops") -> dict[str, Any] | None:
    profile = _profile(profile)
    if not isinstance(message, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request"},
        }
    has_id = "id" in message
    request_id = message.get("id")
    method = message.get("method")
    params = message.get("params") or {}

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def err(code: int, text: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": text},
        }

    if not isinstance(method, str):
        if not has_id:
            return None
        return err(-32600, "Invalid Request: method must be a string")

    if not has_id:
        # Notifications (initialized, cancelled, ...) never get a response.
        return None

    if method == "initialize":
        client_version = params.get("protocolVersion") if isinstance(params, dict) else None
        info = PROFILE_INFO[profile]
        result = {
            "protocolVersion": client_version or DEFAULT_PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": info["server_name"], "version": __version__},
            "instructions": info["instructions"],
        }
        return ok(result)
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": list_tools(profile=profile)})
    if method == "tools/call":
        if not isinstance(params, dict):
            return err(-32602, "Invalid params")
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return err(-32602, "Invalid params: tool name is required")
        return ok(call_tool(name, params.get("arguments"), profile=profile))
    return err(-32601, f"Method not found: {method}")


def serve(
    stdin=None,
    stdout=None,
    profile: str = "ops",
    input_stream=None,
    output_stream=None,
) -> None:
    profile = _profile(profile)
    input_stream = input_stream or stdin or sys.stdin
    output_stream = output_stream or stdout or sys.stdout
    for line in input_stream:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
        else:
            try:
                response = handle_message(message, profile=profile)
            except Exception as exc:  # noqa: BLE001 - never crash the stdio loop
                traceback.print_exc(file=sys.stderr)
                request_id = message.get("id") if isinstance(message, dict) else None
                response = {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32603, "message": f"Internal error: {exc}"},
                }
        if response is not None:
            output_stream.write(json.dumps(response, ensure_ascii=False) + "\n")
            output_stream.flush()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="claude-assistant MCP stdio server")
    parser.add_argument(
        "--profile",
        choices=sorted(PROFILES),
        default="ops",
        help="Tool profile to expose (default: ops)",
    )
    args = parser.parse_args(argv)
    serve(profile=args.profile)


if __name__ == "__main__":
    main()
