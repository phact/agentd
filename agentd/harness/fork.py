"""A conversation without some of its turns, or with only some: a fork of its native
session that the next turn resumes, as if those turns were never had (or as if
only they were).

Claude Code's for now. Its transcript (``<session id>.jsonl``) is a chain of
entries, each naming its parent (``parentUuid``); a session resumes from the
newest one. A turn starts at a message sent to it (a user entry, or one queued
while a turn ran: a ``queued_command`` attachment) and runs to the next one.
The fork is a new session file next to the old one, with the kept turns'
entries chained again; the old session is left as it was. Turns before the
session's last compaction are only in its summary: they can't be taken out.
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

from agentd.harness import transcripts

FORKABLE = ("claude-code",)


def _entries(path: Path) -> list[dict]:
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue  # a line cut short (the CLI still writing it)
    return out


def _chain(entries: list[dict]) -> list[dict]:
    """The entries the session resumes from, oldest first (from the newest one back)."""
    by = {e["uuid"]: e for e in entries if e.get("uuid")}
    leaf = next((e for e in reversed(entries) if e.get("uuid") and not e.get("isSidechain")), None)
    chain, seen = [], set()
    while leaf is not None and leaf["uuid"] not in seen:
        seen.add(leaf["uuid"])
        chain.append(leaf)
        leaf = by.get(leaf.get("parentUuid"))
    return chain[::-1]


def _text(content: Any) -> str | None:
    """A message sent to the session (not a tool's result): its text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(texts) if texts else None
    return None


def _start(entry: dict) -> str | None:
    """The message ``entry`` starts a turn with, or None (it's within one)."""
    if entry.get("type") == "user" and not entry.get("isMeta") and entry.get("promptSource") != "system":
        return _text((entry.get("message") or {}).get("content"))
    if entry.get("type") == "attachment":
        a = entry.get("attachment") or {}
        prompt = a.get("prompt")
        if a.get("type") == "queued_command" and isinstance(prompt, str) \
                and not prompt.lstrip().startswith("<task-notification>"):
            return prompt  # a message sent while a turn ran, taken up in it
    return None


def _turns(chain: list[dict]) -> list[tuple[int, str]]:
    """(index in the chain, message) where each turn starts."""
    return [(i, t) for i, e in enumerate(chain) if (t := _start(e)) is not None]


def claude_turns(path: Path) -> list[str]:
    """The messages a Claude Code session's turns start with, oldest first."""
    return [t for _, t in _turns(_chain(_entries(path)))]


def fork_claude(path: Path, keep: list[bool]) -> str:
    """A new session next to ``path`` with only the turns ``keep`` marks (one flag per
    claude_turns entry; what comes before the first turn stays). Its session id."""
    chain = _chain(_entries(path))
    starts = _turns(chain)
    if len(keep) != len(starts):
        raise ValueError(f"{len(keep)} flags for {len(starts)} turns")
    kept = chain[:starts[0][0]] if starts else list(chain)
    for k, (i, _) in enumerate(starts):
        if keep[k]:
            end = starts[k + 1][0] if k + 1 < len(starts) else len(chain)
            kept += chain[i:end]
    sid = str(uuid.uuid4())
    new = {e["uuid"]: str(uuid.uuid4()) for e in kept}
    lines, parent = [], None
    for e in kept:
        e = {**e, "uuid": new[e["uuid"]], "parentUuid": parent, "sessionId": sid}
        for ref in ("sourceToolAssistantUUID", "logicalParentUuid"):
            if ref in e:
                e[ref] = new.get(e[ref])
        parent = e["uuid"]
        lines.append(json.dumps(e, ensure_ascii=False))
    dst = path.with_name(f"{sid}.jsonl")
    tmp = path.with_name(f".{sid}.tmp")
    tmp.write_text("\n".join(lines) + "\n")
    os.chmod(tmp, path.stat().st_mode & 0o777)
    os.replace(tmp, dst)
    return sid


def _store(client_obj: Any, harness: str) -> Path | None:
    executor = getattr(client_obj, "_agentd_executor", None)
    cwd = getattr(client_obj, "_agentd_cwd", None)
    if executor is None or cwd is None:
        return None
    return transcripts.store_dir(harness, cwd, getattr(executor, "transcripts_dir", None))


def _native(client_obj: Any, response_id: str) -> tuple[dict, Path] | None:
    from agentd.harness.responses import _load

    record = _load(client_obj, response_id)
    if not record or record.get("harness") not in FORKABLE or not record.get("session_id"):
        return None
    store = _store(client_obj, record["harness"])
    path = store and store / f"{record['session_id']}.jsonl"
    return (record, path) if path and path.is_file() else None


def conversation_turns(client_obj: Any, response_id: str) -> list[str] | None:
    """The messages the turns of response ``response_id``'s native session start with,
    oldest first; None if agentd can't fork it (another harness, no session file).
    Blocking I/O."""
    native = _native(client_obj, response_id)
    return claude_turns(native[1]) if native else None


def _messages(messages: list[dict], dropped: list[str], only: bool) -> list[dict]:
    """The record's messages without the turns starting with ``dropped`` (with only
    them, if ``only``); system messages stay."""
    out, keep, waiting = [], True, list(dropped)
    for m in messages:
        if m.get("role") == "user":
            content = m.get("content")
            text = content if isinstance(content, str) else json.dumps(content)
            hit = text in waiting
            if hit:
                waiting.remove(text)
            keep = hit if only else not hit
        if m.get("role") == "system" or keep:
            out.append(m)
    return out


def fork_conversation(client_obj: Any, response_id: str, keep: list[bool]) -> str:
    """A new response continuing response ``response_id``'s conversation with only the
    turns ``keep`` marks (one flag per conversation_turns entry): pass it as the next
    ``previous_response_id``. The old response and its session stay. Blocking I/O."""
    from agentd.harness.chat import _UNKNOWN, record_session_instructions, session_instructions
    from agentd.harness.responses import _new_id, _remember

    native = _native(client_obj, response_id)
    if native is None:
        raise ValueError(f"response {response_id!r} has no session agentd can fork")
    record, path = native
    turns = claude_turns(path)
    sid = fork_claude(path, keep)
    home = getattr(getattr(client_obj, "_agentd_executor", None), "home", None)
    started_with = session_instructions(record["harness"], record["session_id"], home)
    if started_with is not _UNKNOWN:
        record_session_instructions(record["harness"], sid, started_with, home)
    only = sum(keep) <= len(keep) // 2  # fewer kept: name those, else the dropped
    named = [t for t, k in zip(turns, keep) if k == only]
    messages = _messages(record["messages"], named, only)
    reply = next((m["content"] for m in reversed(messages) if m.get("role") == "assistant"), "")
    if messages and messages[-1].get("role") == "assistant":
        messages = messages[:-1]
    rid = _new_id("resp")
    _remember(client_obj, rid, record["harness"], sid, messages, reply)
    return rid
