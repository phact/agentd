"""
Custom OpenAI-compatible upstreams for the Codex harness: Codex config flags,
ModelUpstream, the host proxy's Responses -> chat completions translation
(against an in-process chat server), and, with AGENTD_LIVE=1, Codex in a
sandbox using such an upstream with web search and multi-agent off.
"""
import asyncio
import json
import os
import socket
import tempfile
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from agentd.harness.codex import config_args
from agentd.model_proxy import BearerCredentials, CredentialError, ModelProxy, ModelUpstream, NoCredentials


def test_config_args():
    assert config_args({"web_search": "disabled", "features": {"multi_agent": False}, "n": 3,
                        "tools": ["a", "b"], "empty": {}, "q": 'say "hi"'}) == [
        "-c", 'web_search="disabled"', "-c", "features.multi_agent=false", "-c", "n=3",
        "-c", 'tools=["a", "b"]', "-c", "empty={}", "-c", 'q="say \\"hi\\""']
    with pytest.raises(TypeError):
        config_args({"x": object()})


def test_model_upstream(monkeypatch):
    u = ModelUpstream("http://10.0.2.58:8080/v1/", api="chat")
    assert (u.origin, u.path) == ("http://10.0.2.58:8080", "/v1")
    assert isinstance(u.credentials(), NoCredentials)
    assert isinstance(ModelUpstream("https://x/v1", api_key="k").credentials(), BearerCredentials)
    monkeypatch.delenv("AGENTD_TEST_KEY", raising=False)
    with pytest.raises(CredentialError, match="AGENTD_TEST_KEY"):
        ModelUpstream("https://x/v1", api_key_env="AGENTD_TEST_KEY").credentials()
    monkeypatch.setenv("AGENTD_TEST_KEY", "k")
    assert isinstance(ModelUpstream("https://x/v1", api_key_env="AGENTD_TEST_KEY").credentials(), BearerCredentials)
    with pytest.raises(ValueError):
        ModelUpstream("http://x/v1", api="completions")
    with pytest.raises(ValueError):
        ModelUpstream("10.0.2.58:8080/v1")
    assert ModelUpstream("http://x/v1") == ModelUpstream("http://x/v1"), "hashable: one proxy per upstream"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _chat_server(seen, call_name="exec_command"):
    """A chat-completions-only server: a tool call first, then text using the tool's output."""
    async def chat(request):
        body = await request.json()
        seen.append({"auth": request.headers.get("authorization"), "body": body})
        tool = next((m for m in body["messages"] if m["role"] == "tool"), None)
        if tool is None:
            msg = {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function",
                   "function": {"name": call_name, "arguments": json.dumps({"cmd": "echo ok"})}}]}
            finish = "tool_calls"
        else:
            msg, finish = {"role": "assistant", "content": f"tool said {tool['content']}"}, "stop"
        return web.json_response({"id": "c1", "object": "chat.completion", "created": 0, "model": body["model"],
                                  "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                                  "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}})
    app = web.Application()
    app.router.add_post("/v1/chat/completions", chat)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner, port


def test_proxy_translates_responses_to_chat():
    async def main():
        seen = []
        server, port = await _chat_server(seen)
        sock = Path(tempfile.mkdtemp(dir="/tmp")) / "p.sock"
        proxy = ModelProxy(sock, BearerCredentials("host-key"), f"http://127.0.0.1:{port}", ("/v1/",),
                           responses_via_chat=f"http://127.0.0.1:{port}/v1")
        await proxy.start()
        try:
            tools = [{"type": "function", "name": "exec_command", "description": "run",
                      "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}}}]
            async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(sock))) as http:
                # Streaming, as Codex asks: created first, then each item, then completed.
                body = {"model": "m", "instructions": "be brief", "stream": True, "tools": tools,
                        "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]}]}
                async with http.post("http://x/v1/responses", json=body,
                                     headers={"authorization": "Bearer sandbox-placeholder"}) as r:
                    assert r.status == 200
                    text = await r.text()
                events = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]
                assert [e["type"] for e in events] == ["response.created", "response.output_item.added",
                                                       "response.output_item.done", "response.completed"]
                call = events[2]["item"]
                assert call["type"] == "function_call" and call["name"] == "exec_command"
                assert json.loads(call["arguments"]) == {"cmd": "echo ok"}
                assert [e["sequence_number"] for e in events] == [0, 1, 2, 3]
                assert seen[0]["auth"] == "Bearer host-key", "the host's key replaces the sandbox's"
                assert seen[0]["body"]["messages"][0] == {"role": "system", "content": "be brief"}

                # The tool's output goes back; non-streaming this time.
                body = dict(body, stream=False, input=body["input"] + [
                    {"type": "function_call", "call_id": call["call_id"], "name": "exec_command",
                     "arguments": call["arguments"]},
                    {"type": "function_call_output", "call_id": call["call_id"], "output": "ok"}])
                async with http.post("http://x/v1/responses", json=body) as r:
                    data = await r.json()
                assert [i["type"] for i in data["output"]] == ["message"]
                assert data["output"][0]["content"][0]["text"] == "tool said ok"
                assert any(m["role"] == "tool" for m in seen[1]["body"]["messages"])

                # Other paths pass through; paths outside the base are refused.
                async with http.get("http://x/other") as r:
                    assert r.status == 403
        finally:
            await proxy.stop()
            await server.cleanup()

    asyncio.run(main())


def test_translated_upstream_errors_become_response_failed():
    async def main():
        sock = Path(tempfile.mkdtemp(dir="/tmp")) / "p.sock"
        port = _free_port()  # nothing listens here
        proxy = ModelProxy(sock, NoCredentials(), f"http://127.0.0.1:{port}", ("/v1/",),
                           responses_via_chat=f"http://127.0.0.1:{port}/v1")
        await proxy.start()
        try:
            async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(sock))) as http:
                async with http.post("http://x/v1/responses", json={"model": "m", "input": "hi", "stream": True}) as r:
                    text = await r.text()
            events = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]
            assert [e["type"] for e in events] == ["response.created", "response.failed"]
            assert events[1]["response"]["error"]["message"]
        finally:
            await proxy.stop()

    asyncio.run(main())


def test_a_full_context_reaches_codex_as_one():
    """A server that refuses a prompt too long for its model says so its own way (here a LAN
    engine's, in a stream and as a chat error): Codex gets response.failed with the code it
    takes as a full context. Another error keeps its code. And the request Codex compacts
    with, which has no tools, goes without its tool_choice (such an engine refuses it)."""
    async def main():
        said = {"message": "prompt length 20012 out of range"}
        seen = []

        async def responses(request):
            seen.append(await request.json())
            r = web.StreamResponse(headers={"content-type": "text/event-stream"})
            await r.prepare(request)
            event = {"type": "error", "code": "server_error", "message": said["message"], "param": None}
            await r.write(f"event: error\ndata: {json.dumps(event)}\n\n".encode())
            await r.write_eof()
            return r

        async def chat(request):
            return web.json_response({"detail": said["message"]}, status=400)
        app = web.Application()
        app.router.add_post("/v1/responses", responses)
        app.router.add_post("/v1/chat/completions", chat)
        runner = web.AppRunner(app)
        await runner.setup()
        port = _free_port()
        await web.TCPSite(runner, "127.0.0.1", port).start()
        tmp = Path(tempfile.mkdtemp(dir="/tmp"))
        proxies = [ModelProxy(tmp / "p.sock", NoCredentials(), f"http://127.0.0.1:{port}", ("/v1/",),
                              flatten_namespaces=True),
                   ModelProxy(tmp / "c.sock", NoCredentials(), f"http://127.0.0.1:{port}", ("/v1/",),
                              responses_via_chat=f"http://127.0.0.1:{port}/v1")]

        async def failure(proxy):
            async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(proxy.socket_path))) as http:
                body = {"model": "m", "input": "hi", "stream": True, "tools": [], "tool_choice": "auto"}
                async with http.post("http://x/v1/responses", json=body) as r:
                    text = await r.text()
            events = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]
            assert events[-1]["type"] == "response.failed", text
            assert "event: error" not in text
            return events[-1]["response"]["error"]
        try:
            for proxy in proxies:
                await proxy.start()
                error = await failure(proxy)
                assert error["code"] == "context_length_exceeded" and said["message"] in error["message"], error
            said["message"] = "the model fell over"
            assert (await failure(proxies[0])) == {"code": "server_error", "message": "the model fell over"}
            assert (await failure(proxies[1]))["code"] == "upstream_error"
            assert seen and all("tool_choice" not in body and body["input"] == "hi" for body in seen), seen
        finally:
            for proxy in proxies:
                await proxy.stop()
            await runner.cleanup()

    asyncio.run(main())


NAMESPACED = [{"type": "function", "name": "exec_command", "parameters": {"type": "object"}},
              {"type": "namespace", "name": "mcp__agentd", "description": "Rosey's tools",
               "tools": [{"type": "function", "name": "set_timer", "parameters": {"type": "object"}},
                         {"type": "function", "name": "set_alarm", "description": "an alarm",
                          "parameters": {"type": "object"}}]}]


def test_namespace_tools_go_to_other_servers_as_function_tools():
    """Codex groups MCP tools as namespace tools, which servers other than OpenAI's
    refuse: they get plain function tools, and the calls come back namespaced."""
    async def main():
        seen = []
        call = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "mcp__agentd__set_timer",
                "arguments": "{}"}

        async def responses(request):
            body = await request.json()
            seen.append(body)
            if not body.get("stream"):
                return web.json_response({"id": "r1", "status": "completed", "output": [call]})
            r = web.StreamResponse(headers={"content-type": "text/event-stream"})
            await r.prepare(request)
            events = [{"type": "response.output_item.done", "output_index": 0, "item": call},
                      {"type": "response.completed", "response": {"id": "r1", "output": [call]}}]
            wire = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
            for i in range(0, len(wire), 7):  # events split across chunks
                await r.write(wire[i:i + 7])
            await r.write_eof()
            return r
        app = web.Application()
        app.router.add_post("/v1/responses", responses)
        runner = web.AppRunner(app)
        await runner.setup()
        port = _free_port()
        await web.TCPSite(runner, "127.0.0.1", port).start()
        sock = Path(tempfile.mkdtemp(dir="/tmp")) / "p.sock"
        proxy = ModelProxy(sock, NoCredentials(), f"http://127.0.0.1:{port}", ("/v1/",), flatten_namespaces=True)
        await proxy.start()
        try:
            earlier = [{"type": "function_call", "call_id": "call_0", "namespace": "mcp__agentd", "name": "set_alarm",
                        "arguments": "{}"},
                       {"type": "function_call_output", "call_id": "call_0", "output": "ok"}]
            async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(sock))) as http:
                body = {"model": "m", "stream": True, "tools": NAMESPACED, "input": earlier}
                async with http.post("http://x/v1/responses", json=body) as r:
                    text = await r.text()
                events = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]
                async with http.post("http://x/v1/responses", json=dict(body, stream=False)) as r:
                    data = await r.json()
            assert [(t["type"], t["name"]) for t in seen[0]["tools"]] == [
                ("function", "exec_command"), ("function", "mcp__agentd__set_timer"),
                ("function", "mcp__agentd__set_alarm")]
            assert [t.get("description") for t in seen[0]["tools"][1:]] == ["Rosey's tools", "an alarm"]
            assert seen[0]["input"][0]["name"] == "mcp__agentd__set_alarm" and "namespace" not in seen[0]["input"][0]
            restored = dict(call, namespace="mcp__agentd", name="set_timer")
            assert [e["type"] for e in events] == ["response.output_item.done", "response.completed"]
            assert events[0]["item"] == restored and events[1]["response"]["output"] == [restored]
            assert data["output"] == [restored]
        finally:
            await proxy.stop()
            await runner.cleanup()

    asyncio.run(main())


def test_namespace_tools_through_the_chat_translation():
    async def main():
        seen = []
        server, port = await _chat_server(seen, "mcp__x__exec_command")
        sock = Path(tempfile.mkdtemp(dir="/tmp")) / "p.sock"
        proxy = ModelProxy(sock, NoCredentials(), f"http://127.0.0.1:{port}", ("/v1/",),
                           responses_via_chat=f"http://127.0.0.1:{port}/v1")
        await proxy.start()
        try:
            tools = [{"type": "namespace", "name": "mcp__x", "description": "",
                      "tools": [{"type": "function", "name": "exec_command", "description": "run",
                                 "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}}}]}]
            async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(sock))) as http:
                async with http.post("http://x/v1/responses", json={"model": "m", "tools": tools, "input": "go"}) as r:
                    data = await r.json()
            assert [t["function"]["name"] for t in seen[0]["body"]["tools"]] == ["mcp__x__exec_command"]
            assert data["output"][0]["namespace"] == "mcp__x" and data["output"][0]["name"] == "exec_command"
        finally:
            await proxy.stop()
            await server.cleanup()

    asyncio.run(main())


@pytest.mark.skipif(not os.environ.get("AGENTD_LIVE"), reason="set AGENTD_LIVE=1 for live sandbox tests")
def test_live_codex_on_a_chat_upstream():
    """Codex in a sandbox on a chat-only upstream: runs a command through it, with web search and multi-agent off."""
    from openai import OpenAI

    from agentd.ptc import patch_openai_with_ptc
    from agentd.sandbox.executor import krun_available, default_executor

    seen = []
    loop = asyncio.new_event_loop()
    server, port = loop.run_until_complete(_chat_server(seen))
    import threading
    threading.Thread(target=loop.run_forever, daemon=True).start()
    try:
        from agentd.sandbox.base import DEFAULT_HOME

        (DEFAULT_HOME / "tmp").mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=DEFAULT_HOME / "tmp") as tmp, default_executor() as ex:
            client = patch_openai_with_ptc(
                OpenAI(api_key="unused"), cwd=tmp, executor=ex, harness="codex",
                harness_options={"codex": {
                    "upstream": ModelUpstream(f"http://127.0.0.1:{port}/v1", api="chat", name="test"),
                    "model": "test-model",
                    "config": {"web_search": "disabled", "features": {"multi_agent": False}}}})
            r = client.responses.create(input="Run the command.")
            assert r.output_text.startswith("tool said"), r.output_text
            assert "ok" in r.output_text, "the command ran in the sandbox and its output went back"
        names = {t["function"]["name"] for t in seen[0]["body"]["tools"]}
        assert "exec_command" in names
        assert not names & {"web_search", "multi_agent_v1", "spawn_agent"}, names
        assert seen[0]["body"]["model"] == "test-model"
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_anthropic_proxy_only_forwards_model_calls():
    async def main():
        seen = []

        async def any_path(request):
            seen.append(request.path)
            return web.json_response({})
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", any_path)
        runner = web.AppRunner(app)
        await runner.setup()
        port = _free_port()
        await web.TCPSite(runner, "127.0.0.1", port).start()
        sock = Path(tempfile.mkdtemp(dir="/tmp")) / "p.sock"
        proxy = ModelProxy(sock, BearerCredentials("host-key"), f"http://127.0.0.1:{port}")
        await proxy.start()
        try:
            async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(sock))) as http:
                for path, status in [("/v1/messages?beta=true", 200), ("/v1/messages/count_tokens", 200),
                                     ("/v1/models", 200), ("/v1/messages/batches", 403), ("/v1/files", 403),
                                     ("/v1/sessions", 403), ("/v1/environments", 403), ("/v1/skills", 403)]:
                    async with http.post("http://x" + path, json={}) as r:
                        assert r.status == status, path
            assert seen == ["/v1/messages", "/v1/messages/count_tokens", "/v1/models"]
        finally:
            await proxy.stop()
            await runner.cleanup()

    asyncio.run(main())


def test_compressed_requests_pass_through_as_sent():
    """Codex zstd-compresses its ChatGPT requests: the proxy sends them on untouched."""
    import gzip

    async def main():
        seen = []

        async def any_path(request):
            seen.append((request.headers.get("content-encoding"), await request.read()))
            return web.json_response({})
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", any_path)
        runner = web.AppRunner(app, auto_decompress=False)
        await runner.setup()
        port = _free_port()
        await web.TCPSite(runner, "127.0.0.1", port).start()
        sock = Path(tempfile.mkdtemp(dir="/tmp")) / "p.sock"
        proxy = ModelProxy(sock, NoCredentials(), f"http://127.0.0.1:{port}", ("/v1/",), flatten_namespaces=True)
        await proxy.start()
        try:
            body = gzip.compress(json.dumps({"model": "m", "tools": NAMESPACED}).encode())
            async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(sock))) as http:
                async with http.post("http://x/v1/responses", data=body,
                                     headers={"content-encoding": "gzip", "content-type": "application/json"}) as r:
                    assert r.status == 200
            assert seen == [("gzip", body)]
        finally:
            await proxy.stop()
            await runner.cleanup()

    asyncio.run(main())


def test_claude_sandbox_turns_off_claude_ai():
    from agentd.harness.claude_cli import SANDBOX_SETTINGS, sandbox_env
    assert sandbox_env()["CLAUDE_CODE_DISABLE_ARTIFACT"] == "1"
    assert SANDBOX_SETTINGS == {"enableArtifact": False, "autoUploadSessions": False, "disableRemoteControl": True,
                                "cleanupPeriodDays": 36500}


def test_claude_sandbox_never_sweeps_the_transcript_store():
    # The sandbox's ~/.claude/projects/<workspace> is agentd's store: the CLI's
    # retention sweep must not run against it.
    import json
    from agentd.harness.claude_code import ClaudeCodeHarness
    for live in (True, False):
        argv = ClaudeCodeHarness(executor=None)._argv(model=None, resume=None, append_system_prompt=None, live=live)
        assert json.loads(argv[argv.index("--settings") + 1])["cleanupPeriodDays"] >= 3650
