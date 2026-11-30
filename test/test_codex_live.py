"""
Codex's persistent sessions (agentd.harness.codex_live), live: the real ``codex
app-server`` in a real sandbox making real model calls (Codex logged in on the
host). One process per conversation, new questions folded into a running turn,
interrupt, idle close and resume, and the one-shot ``codex exec`` mode.
"""
import asyncio
import json
import os
import socket
import threading
from pathlib import Path

import pytest
from aiohttp import web

from agentd.harness.codex import CodexHarness
from agentd.model_proxy import ModelUpstream
from test.live import live_tmp

pytestmark = pytest.mark.skipif(
    os.environ.get("AGENTD_LIVE") != "1" or not (Path.home() / ".codex" / "auth.json").exists(),
    reason="set AGENTD_LIVE=1 with Codex logged in on the host (makes real model calls)",
)

SLOW = "Run `sleep {secs}; echo FIRST-DONE` in the shell, then reply with its output."


def _sandboxed(live_executor, test, **harness_kw):
    with live_tmp() as tmp:
        ws = Path(tmp, "ws")
        ws.mkdir()
        with live_executor(transcripts_dir=Path(tmp, "transcripts")) as ex:
            harness = CodexHarness(ex, **harness_kw)

            async def main():
                try:
                    await asyncio.wait_for(test(harness, str(ws)), 300)
                finally:
                    await harness.close()
            asyncio.run(main())


async def _turn(harness, cwd, prompt, **kw):
    return [e async for e in harness.run(prompt, cwd=cwd, **kw)]


def _texts(events):
    return " ".join(e.text for e in events if e.kind in ("text", "result"))


async def _until(cond, secs=60):
    for _ in range(secs * 10):
        if cond():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("timed out")


def test_turns_share_one_app_server(live_executor):
    async def test(harness, cwd):
        first = await _turn(harness, cwd, "Run `uname -s > kernel.txt` in the shell. Remember the code word "
                                          "HERON-7. Reply OK.")
        sid = first[-1].session_id
        assert first[-1].kind == "result" and not first[-1].is_error, _texts(first)
        assert Path(cwd, "kernel.txt").read_text().startswith("Linux"), "Codex runs in the microVM"
        assert any(e.kind == "tool_use" and e.name == "shell" for e in first)
        proc = harness._live[sid]
        second = await _turn(harness, cwd, "What was the code word? Reply with just it.", resume=sid)
        assert second[-1].session_id == sid and "HERON-7" in _texts(second)
        assert harness._live[sid] is proc and proc.alive, "the same app-server answered"
    _sandboxed(live_executor, test)


def test_new_question_folds_into_the_running_turn(live_executor):
    async def test(harness, cwd):
        sid = (await _turn(harness, cwd, "Reply just: ready."))[-1].session_id
        first_events: list = []

        async def first():
            async for e in harness.run(SLOW.format(secs=20), cwd=cwd, resume=sid):
                first_events.append(e)
        task = asyncio.ensure_future(first())
        await _until(lambda: any(e.kind == "tool_use" for e in first_events) or harness._live[sid].turn_id)
        await asyncio.sleep(3)  # the sleep is running
        second = await _turn(harness, cwd, "Also tell me what 2+2 is, and end with the word PELICAN.", resume=sid)
        await task
        end = first_events[-1]
        assert end.kind == "result" and not end.is_error and (end.data or {}).get("continued_by"), end
        text = _texts(second)
        assert second[-1].kind == "result" and not second[-1].is_error, text
        assert "FIRST-DONE" in text and "4" in text and "PELICAN" in text, "the rest of the turn answers both"
    _sandboxed(live_executor, test)


def test_interrupt_stops_the_turn_not_the_session(live_executor):
    async def test(harness, cwd):
        sid = (await _turn(harness, cwd, "Reply just: ready."))[-1].session_id
        events: list = []

        async def slow():
            async for e in harness.run("Run `sleep 60; echo SHOULD-NOT-PRINT` in the shell, then reply DONE.",
                                       cwd=cwd, resume=sid):
                events.append(e)
        task = asyncio.ensure_future(slow())
        await _until(lambda: harness._live.get(sid) is not None and harness._live[sid].turn_id)
        await asyncio.sleep(6)
        assert await harness.interrupt(sid)
        await asyncio.wait_for(task, 20)
        assert events[-1].kind == "result" and events[-1].is_error and (events[-1].data or {}).get("interrupted")
        assert "SHOULD-NOT-PRINT" not in _texts(events)
        after = await _turn(harness, cwd, "Reply just: STILL-HERE", resume=sid)
        assert "STILL-HERE" in _texts(after) and after[-1].session_id == sid
    _sandboxed(live_executor, test)


def test_idle_close_then_resume(live_executor):
    async def test(harness, cwd):
        first = await _turn(harness, cwd, "Remember the code word KESTREL-5. Reply OK.")
        sid = first[-1].session_id
        proc = harness._live[sid]
        await _until(lambda: not proc.alive, 30)
        assert sid not in harness._live, "an idle session is closed and forgotten"
        again = await _turn(harness, cwd, "What was the code word? Reply with just it.", resume=sid)
        assert "KESTREL-5" in _texts(again) and again[-1].session_id == sid, "a new app-server resumed the thread"
        assert harness._live[sid] is not proc
    _sandboxed(live_executor, test, idle_minutes=0.05)


def test_one_shot_mode_still_works(live_executor):
    async def test(harness, cwd):
        events = await _turn(harness, cwd, "Reply just: ONE-SHOT")
        assert "ONE-SHOT" in _texts(events) and not harness._live
    _sandboxed(live_executor, test, persistent=False)


def test_interrupt_through_the_client(live_executor):
    """As Rosey stops an answer: agentd.interrupt(client) ends the streaming response; the
    conversation goes on in the same thread."""
    from openai import AsyncOpenAI

    from agentd import interrupt, patch_openai_with_ptc

    with live_tmp() as tmp:
        ws = Path(tmp, "ws")
        ws.mkdir()
        with live_executor(transcripts_dir=Path(tmp, "transcripts")) as ex:
            client = patch_openai_with_ptc(AsyncOpenAI(api_key="unused"), cwd=str(ws), executor=ex, harness="codex")

            async def main():
                first = await client.responses.create(model=None, input="Reply just: ready.", harness="codex")
                stream = await client.responses.create(
                    model=None, input="Run `sleep 60; echo SHOULD-NOT-PRINT` in the shell, then reply DONE.",
                    harness="codex", stream=True, previous_response_id=first.id)
                seen = []

                async def read():
                    async for ev in stream:
                        seen.append(ev)
                task = asyncio.ensure_future(read())
                proc = next(iter(client._harness_objs["codex"]._live.values()))
                await _until(lambda: proc.turn_id is not None)
                await asyncio.sleep(6)
                assert await interrupt(client)
                await asyncio.wait_for(task, 20)
                assert "SHOULD-NOT-PRINT" not in str(seen)
                after = await client.responses.create(model=None, input="Reply just: STILL-HERE", harness="codex",
                                                      previous_response_id=first.id)
                assert "STILL-HERE" in after.output_text
                await client._harness_objs["codex"].close()
            asyncio.run(main())


async def _small_model(seen: list, room: int = 9000) -> int:
    """A Responses server whose model takes ``room`` characters of conversation more than
    the first request's, and refuses a longer one the way a LAN engine does. Its port."""
    limit: list[int] = []

    async def responses(request):
        body = await request.json()
        size = len(json.dumps(body["input"]))
        limit or limit.append(size + room)
        r = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await r.prepare(request)
        if size > limit[0]:
            seen.append("full")
            events = [{"type": "error", "code": "server_error", "message": f"prompt length {size // 4} out of range",
                       "param": None}]
        else:
            seen.append("ok")
            item = {"type": "message", "id": f"msg_{len(seen)}", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": f"ANSWER-{len(seen)} " + "y" * 2500, "annotations": []}]}
            events = [{"type": "response.output_item.done", "output_index": 0, "item": item},
                      {"type": "response.completed", "response": {"id": f"r{len(seen)}", "output": [item], "usage": {
                          "input_tokens": size // 4, "output_tokens": 600, "total_tokens": size // 4 + 600}}}]
        for e in events:
            await r.write(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())
        await r.write_eof()
        return r
    app = web.Application(client_max_size=64 << 20)
    app.router.add_post("/v1/responses", responses)
    runner = web.AppRunner(app)
    await runner.setup()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return port


def test_a_full_context_is_compacted_and_the_message_asked_again(live_executor):
    """A conversation outgrows a model with a small context: the turn that didn't fit is
    answered all the same, by the same session, once Codex compacted it."""
    seen: list[str] = []
    loop = asyncio.new_event_loop()
    port = loop.run_until_complete(_small_model(seen))
    threading.Thread(target=loop.run_forever, daemon=True).start()

    async def test(harness, cwd):
        sid = None
        for i in range(8):
            events = await _turn(harness, cwd, f"Question {i}.", resume=sid)
            assert events[-1].kind == "result" and not events[-1].is_error, (seen, _texts(events))
            assert sid in (None, events[-1].session_id)
            sid = events[-1].session_id
            if "full" in seen:
                break
        assert "full" in seen and seen[-1] == "ok", seen
        assert "ANSWER" in events[-1].text and harness._live[sid].alive
    try:
        _sandboxed(live_executor, test, upstream=ModelUpstream(f"http://127.0.0.1:{port}/v1", name="test"),
                   model="test-model", config={"web_search": "disabled", "features": {"multi_agent": False}})
    finally:
        loop.call_soon_threadsafe(loop.stop)
