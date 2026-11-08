"""
A conversation without some of its turns, or with only some (agentd.harness.fork):
the fork of a Claude Code transcript, offline; and live, the real ``claude`` CLI
resuming a fork through a patched client, remembering only the turns kept.
"""
import asyncio
import json
from pathlib import Path

from agentd.harness.fork import claude_turns, fork_claude
from test.live import live, live_tmp


def _entry(uid, parent, kind, **kw):
    return {"uuid": uid, "parentUuid": parent, "type": kind, "sessionId": "old", "isSidechain": False, **kw}


def _user(uid, parent, text, source="sdk"):
    return _entry(uid, parent, "user", message={"role": "user", "content": text}, promptSource=source)


def _said(uid, parent, text):
    return _entry(uid, parent, "assistant", message={"role": "assistant", "content": [{"type": "text", "text": text}]})


def _transcript(tmp):
    entries = [
        _entry("e0", None, "attachment", attachment={"type": "environment"}),
        _user("u1", "e0", "first"),
        _said("a1", "u1", "one"),
        _user("u2", "a1", "second"),
        _entry("t2", "u2", "assistant", message={"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}]}),
        _entry("r2", "t2", "user", message={"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}]}, sourceToolAssistantUUID="t2"),
        _entry("q2", "r2", "attachment", attachment={"type": "queued_command", "prompt": "and also"}),
        _said("a2", "q2", "two"),
        _user("n3", "a2", "<task-notification>done</task-notification>", source="system"),
        _said("a3", "n3", "noted"),
        {"type": "last-prompt", "lastPrompt": "second"},
        _user("u4", "a3", "fourth"),
        _said("a4", "u4", "four"),
        _said("x9", "a1", "an abandoned branch"),  # older than the leaf below
        _said("a5", "a4", "four, still"),
    ]
    path = Path(tmp, "old.jsonl")
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
    return path


def _chain(path):
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    by = {e["uuid"]: e for e in entries}
    e, out = entries[-1], []
    while e is not None:
        out.append(e)
        e = by.get(e["parentUuid"])
    assert len(out) == len(entries), "every entry is on the one chain"
    return out[::-1]


def test_turns_start_at_each_message(tmp_path):
    assert claude_turns(_transcript(tmp_path)) == ["first", "second", "and also", "fourth"]


def test_fork_without_a_turn(tmp_path):
    old = _transcript(tmp_path)
    before = old.read_text()
    sid = fork_claude(old, [True, False, True, True])
    new = old.with_name(f"{sid}.jsonl")
    chain = _chain(new)
    texts = [str((e.get("message") or {}).get("content") or e.get("attachment")) for e in chain]
    assert not any("second" in t or "toolu_1" in t for t in texts), "the turn and its tool use are gone"
    assert claude_turns(new) == ["first", "and also", "fourth"]
    assert chain[0]["parentUuid"] is None and {e["sessionId"] for e in chain} == {sid}
    assert not {e["uuid"] for e in chain} & {"u1", "a1", "u4"}, "new entry ids"
    assert old.read_text() == before, "the old session is left as it was"


def test_fork_with_only_some(tmp_path):
    old = _transcript(tmp_path)
    sid = fork_claude(old, [False, True, True, False])
    chain = _chain(old.with_name(f"{sid}.jsonl"))
    assert claude_turns(old.with_name(f"{sid}.jsonl")) == ["second", "and also"]
    assert chain[0]["attachment"] == {"type": "environment"}, "what comes before the first turn stays"
    result = next(e for e in chain if e.get("sourceToolAssistantUUID"))
    tool_use = next(e for e in chain if "toolu_1" in json.dumps(e.get("message")) and e["type"] == "assistant")
    assert result["sourceToolAssistantUUID"] == tool_use["uuid"], "references follow the new ids"


@live
def test_a_fork_remembers_only_what_it_kept(live_executor):
    from openai import AsyncOpenAI

    from agentd import conversation_turns, fork_conversation, patch_openai_with_ptc

    with live_tmp() as tmp:
        ws = Path(tmp, "ws")
        ws.mkdir()
        with live_executor(transcripts_dir=Path(tmp, "transcripts")) as ex:
            client = patch_openai_with_ptc(AsyncOpenAI(api_key="unused"), cwd=str(ws), executor=ex,
                                           harness="claude-code")

            async def ask(text, previous=None):
                return await client.responses.create(model="claude-haiku-4-5", input=text, harness="claude-code",
                                                      previous_response_id=previous)

            async def main():
                r = None
                for word in ("HERON", "MARMOT", "OTTER"):
                    r = await ask(f"Remember the code word {word}. Reply just OK.", r and r.id)
                turns = conversation_turns(client, r.id)
                assert [("MARMOT" in t) for t in turns] == [False, True, False]
                without = fork_conversation(client, r.id, [True, False, True])
                only = fork_conversation(client, r.id, [False, True, False])
                ask_words = "List every code word I asked you to remember, in order, nothing else."
                a = (await ask(ask_words, without)).output_text
                assert "HERON" in a and "OTTER" in a and "MARMOT" not in a, a
                b = (await ask(ask_words, only)).output_text
                assert "MARMOT" in b and "HERON" not in b and "OTTER" not in b, b
                c = (await ask(ask_words, r.id)).output_text
                assert all(w in c for w in ("HERON", "MARMOT", "OTTER")), "the old conversation is as it was"
                await client._harness_objs["claude-code"].close()
            asyncio.run(asyncio.wait_for(main(), 400))
