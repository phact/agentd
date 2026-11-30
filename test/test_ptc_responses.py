"""
PTC through the Responses API shares the harnesses' response store: a fake
model and executor check that previous_response_id replays the conversation
(from PTC or any harness), and that PTC responses can be continued elsewhere.
"""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentd import ptc
from agentd.harness import responses as hr


def _response(rid, text):
    part = SimpleNamespace(type="output_text", text=text)
    return SimpleNamespace(id=rid, output=[SimpleNamespace(type="message", content=[part])],
                           instructions=None, previous_response_id=None)


class FakeModel:
    """Replies from a script; records each call's input and kwargs."""

    def __init__(self, *replies):
        self.replies, self.calls, self.n = list(replies), [], 0

    def __call__(self, _self, *args, model, input, **kwargs):
        self.n += 1
        self.calls.append({"input": [dict(m) for m in input], "kwargs": kwargs})
        return _response(f"resp_{self.n}", self.replies.pop(0))

    def stream(self, _self, *args, model, input, **kwargs):
        self.n += 1
        self.calls.append({"input": [dict(m) for m in input], "kwargs": kwargs})
        text, rid = self.replies.pop(0), f"resp_{self.n}"
        yield SimpleNamespace(type="response.output_text.delta", delta=text)
        yield SimpleNamespace(type="response.completed", response=_response(rid, text))


class FakeExecutor:
    def execute_bash(self, code, cwd):
        return f"ran: {code.strip()}", 0


class Client:
    pass


@pytest.fixture(autouse=True)
def no_skills(monkeypatch, tmp_path):
    monkeypatch.setattr(hr, "RESPONSES_DIR", tmp_path / "responses")

    async def setup(*a, **k):
        return {}, "unused", ""
    monkeypatch.setattr(ptc, "setup_skills_directory", setup)


def ptc_call(client, model, input_data, **kwargs):
    resource = SimpleNamespace(_client=client)
    return asyncio.run(ptc._handle_ptc_responses_call(
        resource, (), "gpt-4o", input_data, None, Path("/tmp"), FakeExecutor(), kwargs,
        False, model, None, {}, None, None))


def ptc_stream(client, model, input_data, **kwargs):
    resource = SimpleNamespace(_client=client)

    async def run():
        gen = await ptc._handle_ptc_responses_streaming(
            resource, (), "gpt-4o", input_data, None, Path("/tmp"), FakeExecutor(), kwargs,
            False, model.stream, None, {}, None, None)
        return [e async for e in gen]
    return asyncio.run(run())


def _roles(messages):
    return [(m["role"], m["content"]) for m in messages]


def test_previous_response_id_replays_the_ptc_conversation():
    client = Client()
    model = FakeModel("Let me check.\n```bash:execute\necho hi\n```", "It said hi.", "Yes: hi.")
    r1 = ptc_call(client, model, "run echo", instructions="be brief")
    assert r1.id == "resp_2" and r1.instructions == "be brief"
    first = model.calls[0]
    assert "previous_response_id" not in first["kwargs"] and "instructions" not in first["kwargs"]
    assert first["input"][0]["role"] == "system" and first["input"][0]["content"].startswith("be brief")

    record = hr._load(client, "resp_2")
    assert record["harness"] == "ptc"
    roles = [r for r, _ in _roles(record["messages"])]
    assert roles == ["system", "user", "assistant", "user", "assistant"], "code rounds are part of the record"
    assert record["messages"][0]["content"] == "be brief", "PTC guidance isn't stored"
    assert "ran: echo hi" in record["messages"][3]["content"]

    r2 = ptc_call(client, model, "what did it say?", previous_response_id=r1.id)
    replay = model.calls[2]
    assert "previous_response_id" not in replay["kwargs"], "the store, not the provider, holds the history"
    contents = [m["content"] for m in replay["input"]]
    assert "run echo" in contents and "It said hi." in contents and contents[-1] == "what did it say?"
    assert replay["input"][0]["content"].startswith("be brief"), "omitted instructions carry over"
    assert r2.previous_response_id == "resp_2"


def test_switching_between_ptc_and_a_harness_keeps_the_history():
    client = Client()
    # A Codex response, continued with PTC: its conversation is replayed.
    hr._remember(client, "resp_codex", "codex", "thread-9",
                 [{"role": "user", "content": "the code word is EGRET-3"}], "noted")
    model = FakeModel("EGRET-3")
    r = ptc_call(client, model, "what was the code word?", previous_response_id="resp_codex")
    assert _roles(model.calls[0]["input"])[1:] == [
        ("user", "the code word is EGRET-3"), ("assistant", "noted"), ("user", "what was the code word?")]

    # And the PTC response continued with a harness: a new session seeded with it all.
    messages, resume = hr._conversation(client, "codex", "and again?", None, r.id)
    assert resume is None, "a PTC response has no native session"
    assert _roles(messages) == [("user", "the code word is EGRET-3"), ("assistant", "noted"),
                                ("user", "what was the code word?"), ("assistant", "EGRET-3"),
                                ("user", "and again?")]


def test_a_long_conversation_is_replayed_from_its_end():
    client = Client()
    old = [{"role": "system", "content": "be brief"}]
    for i in range(6):
        old += [{"role": "user", "content": f"question {i} " + "q" * 90}]
        if i < 5:
            old += [{"role": "assistant", "content": f"answer {i} " + "a" * 90}]
    hr._remember(client, "resp_long", "claude-code", "sess-1", old, "answer 5 " + "a" * 90)
    model = FakeModel("fine")
    r = ptc_call(client, model, "and now?", previous_response_id="resp_long", history_chars=350)
    sent = model.calls[0]
    assert "history_chars" not in sent["kwargs"]
    assert [m["role"] for m in sent["input"]] == ["system", "user", "assistant", "user"]
    assert sent["input"][0]["content"].startswith("be brief")
    assert sent["input"][1]["content"].startswith("[10 earlier messages of this conversation aren't shown]\n\nquestion 5 ")
    assert sent["input"][2]["content"].startswith("answer 5 ") and sent["input"][3]["content"] == "and now?"
    # What's kept on disk is still all of it, for a harness or model with room for it.
    assert len(hr._load(client, r.id)["messages"]) == len(old) + 3

    model = FakeModel("fine")
    ptc_call(client, model, "and now?", previous_response_id="resp_long")
    assert len(model.calls[0]["input"]) == len(old) + 2, "it fits: all of it"


def test_unknown_previous_response_id_goes_to_the_provider():
    client = Client()
    model = FakeModel("ok")
    ptc_call(client, model, "hi", previous_response_id="resp_from_openai", instructions="x")
    assert model.calls[0]["kwargs"]["previous_response_id"] == "resp_from_openai"
    assert model.calls[0]["kwargs"]["instructions"] == "x"
    assert hr._load(client, "resp_1") is None, "a provider-side conversation isn't recorded"


def test_streaming_records_under_every_round():
    client = Client()
    model = FakeModel("```bash:execute\necho hi\n```", "It said hi.")
    events = ptc_stream(client, model, "run echo")
    completed = [e.response.id for e in events if getattr(e, "type", None) == "response.completed"]
    assert completed == ["resp_1", "resp_2"]
    for rid in completed:
        record = hr._load(client, rid)
        assert record["messages"][-1] == {"role": "assistant", "content": "It said hi."}

    model2 = FakeModel("hi")
    ptc_stream(client, model2, "what did it say?", previous_response_id="resp_2")
    assert [m["content"] for m in model2.calls[0]["input"]][-2:] == ["It said hi.", "what did it say?"]


class SlowExecutor:
    """Async fences that take a while; notes whether one was cancelled."""

    def __init__(self, secs):
        self.secs, self.cancelled = secs, False

    async def execute_bash_async(self, code, cwd):
        try:
            await asyncio.sleep(self.secs)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return f"ran: {code.strip()}", 0


class AsyncModel(FakeModel):
    async def astream(self, _self, *args, model, input, **kwargs):
        gen = self.stream(_self, *args, model=model, input=input, **kwargs)

        async def events():
            for event in gen:
                yield event
        return events()


def _start(client, model, executor, input_data, **kwargs):
    return ptc._handle_ptc_responses_streaming(
        SimpleNamespace(_client=client), (), "gpt-4o", input_data, None, Path("/tmp"), executor, kwargs,
        True, None, model.astream, {}, None, None)


def test_a_question_during_a_run_joins_it():
    """As with the live harnesses: taken in before the next model call; the rest answers it."""
    client = Client()
    hr._remember(client, "resp_0", "ptc", None, [{"role": "user", "content": "hi"}], "hello")
    model = AsyncModel("```bash:execute\nsleep 1\n```", "Slept, and 2+2 is 4.")

    async def go():
        first = await _start(client, model, SlowExecutor(0.5), "sleep a bit", previous_response_id="resp_0")
        first_events = []

        async def read():
            async for e in first:
                first_events.append(e)
        reading = asyncio.ensure_future(read())
        await asyncio.sleep(0.2)  # the fence is running
        second = await _start(client, model, SlowExecutor(0.5), "also, 2+2?", previous_response_id="resp_0")
        second_events = [e async for e in second]
        await reading
        return first_events, second_events
    first_events, second_events = asyncio.run(go())
    assert any(getattr(e, "type", "") == "response.output_item.done" for e in first_events), "the fence's result"
    texts = [getattr(e, "delta", "") for e in second_events]
    assert "Slept, and 2+2 is 4." in texts and not any("Slept" in getattr(e, "delta", "") for e in first_events)
    assert len(model.calls) == 2, "one run: no second loop for the question"
    assert [m["content"] for m in model.calls[1]["input"]][-1] == "also, 2+2?", "after the fence's result"
    record = hr._load(client, "resp_2")
    assert [m["content"] for m in record["messages"] if m["role"] == "user"][-1] == "also, 2+2?"


def test_interrupt_stops_a_run_and_its_fence():
    from agentd import interrupt

    client = Client()
    hr._remember(client, "resp_0", "ptc", None, [{"role": "user", "content": "hi"}], "hello")
    model = AsyncModel("```bash:execute\nsleep 60\n```", "never")
    slow = SlowExecutor(60)

    async def go():
        stream = await _start(client, model, slow, "sleep long", previous_response_id="resp_0")
        reading = asyncio.ensure_future(_drain(stream))
        await asyncio.sleep(0.2)
        assert await interrupt(client)
        await asyncio.wait_for(reading, 2)
        assert not client._ptc_runs, "the run is gone"
    asyncio.run(go())
    assert slow.cancelled and len(model.calls) == 1


async def _drain(stream):
    return [e async for e in stream]


def test_a_long_tool_list_has_first_sentences():
    def tool(desc):
        return {"function": {"description": desc, "parameters": {
            "type": "object", "properties": {"what": {"type": "string"}}, "required": ["what"]}}}

    few = {"share": tool("Share a thing with someone\n(by name). Only when asked.\n\nwhat: the thing.")}
    assert "- `share(what: str)` - Share a thing with someone\n(by name). Only when asked.\n\nwhat: the thing." \
        in ptc.generate_tool_manifest(few)

    many = {**few, **{f"tool_{i}": tool("Does a thing. " + "More about it. " * 40) for i in range(60)}}
    listed = ptc.generate_tool_manifest(many)
    assert "- `share(what: str)` - Share a thing with someone (by name).\n" in listed
    assert "- `tool_3(what: str)` - Does a thing.\n" in listed and "More about it" not in listed
    assert "help(NAME)" in listed and len(listed) < 4000
    assert ptc._first_sentence("x" * 300).endswith("…") and len(ptc._first_sentence("x" * 300)) == 160
