"""Slack mrkdwn conversion and message splitting helpers."""

from __future__ import annotations

import re

_CODE_FENCE_RE = re.compile(r"^\s*```")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^(\s*)[*+]\s+(.*)$")
_LINK_RE = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)\s]+)\)")
_BOLD_STAR_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_BOLD_UNDER_RE = re.compile(r"__(?=\S)(.+?)(?<=\S)__")
_STRIKE_RE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_INLINE_CODE_SPLIT_RE = re.compile(r"(`[^`\n]+`)")


def _convert_inline(text: str) -> str:
    text = _LINK_RE.sub(lambda m: f"<{m.group(2)}|{m.group(1)}>", text)
    text = _BOLD_STAR_RE.sub(r"*\1*", text)
    text = _BOLD_UNDER_RE.sub(r"*\1*", text)
    text = _STRIKE_RE.sub(r"~\1~", text)
    return text


def _convert_line(line: str) -> str:
    heading = _HEADING_RE.match(line)
    if heading:
        title = _convert_inline(heading.group(1).strip())
        return f"*{title}*"
    bullet = _BULLET_RE.match(line)
    if bullet:
        indent, body = bullet.groups()
        return f"{indent}- {_convert_inline(body)}"
    parts = _INLINE_CODE_SPLIT_RE.split(line)
    return "".join(part if part.startswith("`") and part.endswith("`") else _convert_inline(part)
                   for part in parts)


def to_slack_mrkdwn(text: str) -> str:
    """Convert common Markdown constructs to Slack mrkdwn, preserving code fences."""
    lines = str(text).split("\n")
    in_code = False
    out: list[str] = []
    for line in lines:
        if _CODE_FENCE_RE.match(line):
            in_code = not in_code
            out.append(line)
            continue
        out.append(line if in_code else _convert_line(line))
    return "\n".join(out)


def tail_truncate(text: str, limit: int) -> str:
    """Return at most ``limit`` characters, keeping the tail (useful for streaming updates)."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return "…" + text[-(limit - 1) :]


def split_slack_message(text: str, limit: int = 3900) -> list[str]:
    """Split text into Slack-safe chunks <= ``limit`` characters.

    Splits prefer line boundaries, hard-split overly long lines, and close/reopen
    triple-backtick code fences so every chunk is independently valid mrkdwn.
    """
    if limit < 20:
        raise ValueError("limit must be at least 20 characters")
    text = str(text).strip("\n")
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current = ""
    inside_fence = False

    def flush() -> None:
        nonlocal current
        if not current:
            return
        if inside_fence:
            chunk = current + "\n```"
        else:
            chunk = current
        chunks.append(chunk)
        current = "```" if inside_fence else ""

    lines = text.split("\n")
    for line in lines:
        new_inside = inside_fence
        if _CODE_FENCE_RE.match(line):
            new_inside = not inside_fence
        # Re-open a split fence at the start of the next chunk.
        prospective = line if not current else current + "\n" + line
        close_cost = len("\n```") if new_inside else 0
        if len(prospective) + close_cost <= limit:
            current = prospective
            inside_fence = new_inside
            continue

        if current and current != "```":
            flush()
            # After flush, ``current`` is "```" if we are still inside a fence.
            prospective = line if not current else current + "\n" + line
            new_inside = inside_fence
            if _CODE_FENCE_RE.match(line):
                new_inside = not inside_fence
            close_cost = len("\n```") if new_inside else 0
            if len(prospective) + close_cost <= limit:
                current = prospective
                inside_fence = new_inside
                continue

        # The line itself is longer than the remaining space: hard-split it.
        remaining = line
        while remaining:
            if current and current != "```" and len(current) + 1 + len("\n```") >= limit:
                flush()
            prefix_cost = len(current) + (1 if current else 0)
            close_cost = len("\n```") if inside_fence else 0
            # Reserve room for the artificial closing fence if we are in a code block.
            available = limit - prefix_cost - close_cost
            if available <= 0:
                flush()
                continue
            piece = remaining[:available]
            remaining = remaining[available:]
            if current:
                current = current + "\n" + piece
            else:
                current = piece
            if remaining:
                flush()
        # Update fence state after the line content (fence lines are short, so
        # normally handled by the fast path above; keep state consistent).
        if _CODE_FENCE_RE.match(line):
            inside_fence = new_inside

    if current:
        if inside_fence:
            chunks.append(current + "\n```")
        else:
            chunks.append(current)
    # Drop empty chunks that can appear when a carry fence closes immediately.
    cleaned: list[str] = []
    for chunk in chunks:
        chunk = chunk.strip("\n")
        if chunk:
            cleaned.append(chunk)
    return cleaned
