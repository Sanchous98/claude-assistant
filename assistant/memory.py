"""Persistent markdown notes ("memory") stored in MEMORY_DIR.

Each note is a plain markdown file with a tiny JSON-backed front matter:

    ---
    id: "deploy-checklist"
    title: "Deploy checklist"
    tags: ["deploy", "ops"]
    created_at: "2026-12-17T21:00:00+00:00"
    updated_at: "2026-12-17T21:00:00+00:00"
    ---
    Note body...

Files are human-readable, survive container restarts when MEMORY_DIR is a
persistent volume, and can be inspected/grepped with normal Linux tools.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .config import env_path
from .errors import ConfigError

_SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")

_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _slugify(title: str) -> str:
    text = title.strip().lower()
    text = "".join(_TRANSLIT.get(ch, ch) for ch in text)
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    if len(text) > 80:
        text = text[:80].rstrip("-")
    if not text:
        text = "note-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return text


def _normalize_tags(tags: Iterable[str] | None) -> list[str]:
    result: list[str] = []
    for tag in tags or []:
        value = str(tag).strip()
        if value and value not in result:
            result.append(value)
    return result


@dataclass
class Note:
    id: str
    title: str
    content: str
    tags: list[str]
    created_at: str
    updated_at: str

    def to_summary(self, snippet: str = "") -> dict:
        data = {
            "id": self.id,
            "title": self.title,
            "tags": self.tags,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if snippet:
            data["snippet"] = snippet
        return data

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "content": self.content,
            "tags": self.tags,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class MemoryStore:
    """File-backed notes store with upsert, search and list operations."""

    def __init__(self, directory: str | Path | None = None) -> None:
        if directory is None:
            directory = env_path("MEMORY_DIR", "/data/memory")
        self.directory = Path(directory)

    @classmethod
    def from_env(cls) -> "MemoryStore":
        return cls(env_path("MEMORY_DIR", "/data/memory"))

    def _ensure_dir(self) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConfigError(f"Cannot create memory directory {self.directory}: {exc}") from exc

    def _path_for(self, note_id: str) -> Path:
        if not _SAFE_ID_RE.match(note_id):
            raise ValueError(
                "Invalid note id. Use lowercase latin letters, digits, '.', '_' or '-' "
                "(up to 128 chars)."
            )
        return self.directory / f"{note_id}.md"

    # ---------------------------------------------------------------- parsing
    @staticmethod
    def _render(note: Note) -> str:
        lines = ["---"]
        lines.append(f"id: {json.dumps(note.id, ensure_ascii=False)}")
        lines.append(f"title: {json.dumps(note.title, ensure_ascii=False)}")
        lines.append(f"tags: {json.dumps(note.tags, ensure_ascii=False)}")
        lines.append(f"created_at: {json.dumps(note.created_at, ensure_ascii=False)}")
        lines.append(f"updated_at: {json.dumps(note.updated_at, ensure_ascii=False)}")
        lines.append("---")
        return "\n".join(lines) + "\n" + note.content.rstrip() + "\n"

    @staticmethod
    def _parse(raw: str, fallback_id: str) -> Note:
        if not raw.startswith("---\n"):
            # Be tolerant of manually created markdown notes without front matter.
            title = raw.splitlines()[0].lstrip("# ").strip() if raw.strip() else fallback_id
            now = _now()
            return Note(
                id=fallback_id,
                title=title or fallback_id,
                content=raw.strip(),
                tags=[],
                created_at=now,
                updated_at=now,
            )
        end = raw.find("\n---\n", 4)
        if end == -1:
            raise ValueError("Unterminated front matter")
        header = raw[4:end]
        body = raw[end + 5 :].strip()
        meta: dict[str, object] = {}
        for line in header.splitlines():
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            key = key.strip()
            raw_value = value.strip()
            try:
                meta[key] = json.loads(raw_value)
            except json.JSONDecodeError:
                meta[key] = raw_value.strip('"')
        now = _now()
        tags = meta.get("tags", [])
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        if not isinstance(tags, list):
            tags = []
        return Note(
            id=str(meta.get("id", fallback_id)),
            title=str(meta.get("title", fallback_id)),
            content=body,
            tags=[str(t) for t in tags],
            created_at=str(meta.get("created_at", now)),
            updated_at=str(meta.get("updated_at", now)),
        )

    def _load(self, path: Path) -> Note:
        raw = path.read_text(encoding="utf-8")
        return self._parse(raw, path.stem)

    def _iter_notes(self) -> Iterable[tuple[Path, Note | None]]:
        if not self.directory.exists():
            return
        for path in sorted(self.directory.glob("*.md")):
            if not path.is_file():
                continue
            try:
                yield path, self._load(path)
            except (OSError, ValueError, json.JSONDecodeError):
                yield path, None

    # ------------------------------------------------------------------ tools
    def save(self, title: str, content: str, tags: Iterable[str] | None = None,
             note_id: str | None = None) -> dict:
        title = str(title).strip()
        if not title:
            raise ValueError("title must not be empty")
        content = str(content)
        self._ensure_dir()
        if note_id is not None:
            note_id = str(note_id).strip().lower()
            path = self._path_for(note_id)
        else:
            note_id = _slugify(title)
            path = self._path_for(note_id)
        now = _now()
        created_at = now
        if path.exists():
            try:
                created_at = self._load(path).created_at
            except (OSError, ValueError):
                pass
        note = Note(
            id=note_id,
            title=title,
            content=content,
            tags=_normalize_tags(tags),
            created_at=created_at,
            updated_at=now,
        )
        payload = self._render(note)
        self._ensure_dir()
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".md", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp:
                tmp.write(payload)
            os.replace(tmp_name, path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        return note.to_dict()

    def read(self, note_id: str) -> dict | None:
        path = self._path_for(str(note_id).strip().lower())
        if not path.exists():
            return None
        try:
            note = self._load(path)
        except (OSError, ValueError, json.JSONDecodeError):
            return None
        return note.to_dict()

    def delete(self, note_id: str) -> bool:
        path = self._path_for(str(note_id).strip().lower())
        if not path.exists():
            return False
        path.unlink()
        return True

    def list(self, limit: int = 50, tag: str | None = None) -> list[dict]:
        notes: list[Note] = []
        tag_filter = tag.strip().lower() if tag else None
        for _, note in self._iter_notes():
            if note is None:
                continue
            if tag_filter and tag_filter not in {t.lower() for t in note.tags}:
                continue
            notes.append(note)
        notes.sort(key=lambda n: (n.updated_at, n.id), reverse=True)
        result = []
        for note in notes[: max(1, min(int(limit), 200))]:
            summary = note.to_summary()
            summary["preview"] = " ".join(note.content.split())[:200]
            result.append(summary)
        return result

    def search(self, query: str, limit: int = 10) -> list[dict]:
        q = str(query).strip().lower()
        if not q:
            return []
        words = [w for w in q.split() if w]
        matches: list[tuple[int, Note, str]] = []
        for _, note in self._iter_notes():
            if note is None:
                continue
            haystack_title = note.title.lower()
            haystack_tags = " ".join(note.tags).lower()
            haystack_content = note.content.lower()
            combined = f"{haystack_title}\n{haystack_tags}\n{haystack_content}"
            if q not in combined and not all(w in combined for w in words):
                continue
            score = 0
            if q in haystack_title:
                score += 5
            if q in haystack_tags:
                score += 3
            score += combined.count(q)
            score += sum(1 for w in words if w in combined)
            snippet = self._snippet(note.content, words[0])
            matches.append((score, note, snippet))
        matches.sort(key=lambda item: (item[0], item[1].updated_at), reverse=True)
        result = []
        for score, note, snippet in matches[: max(1, min(int(limit), 50))]:
            item = note.to_summary(snippet)
            item["score"] = score
            result.append(item)
        return result

    @staticmethod
    def _snippet(content: str, needle: str, width: int = 200) -> str:
        flat = " ".join(content.split())
        idx = flat.lower().find(needle)
        if idx == -1:
            return flat[:width] + ("…" if len(flat) > width else "")
        start = max(0, idx - width // 3)
        end = min(len(flat), start + width)
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(flat) else ""
        return prefix + flat[start:end] + suffix
