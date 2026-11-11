"""
agentd.start_tools: a patched client's host tools answer through its bridge before
any turn (a served app's server calls them on its own), and a turn after it keeps
the same bridge.
"""
import asyncio
import json
import shutil
import socket
import tempfile
from pathlib import Path
from types import SimpleNamespace

from openai import AsyncOpenAI

from agentd import patch_openai_with_ptc, start_tools


class FakeExecutor:
    def __init__(self, run_dir):
        self.bridge_socket_path = Path(run_dir, "b.sock")
        self.tools = SimpleNamespace(
            schemas={"ping": {"name": "ping", "description": "Ping.",
                              "parameters": {"type": "object", "properties": {}}}},
            functions={"ping": lambda: {"pong": True}})
        self.skills_dir = None


def _call(path, tool):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(str(path))
        s.sendall(f"POST /call/{tool} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                  f"Content-Length: 2\r\nConnection: close\r\n\r\n{{}}".encode())
        out = b""
        while chunk := s.recv(4096):
            out += chunk
    return json.loads(out.split(b"\r\n\r\n", 1)[1])


def test_tools_answer_before_any_turn(tmp_path):
    run_dir = tempfile.mkdtemp(prefix="agentd-", dir="/tmp")  # a Unix socket's path must be short
    try:
        ex = FakeExecutor(run_dir)
        client = patch_openai_with_ptc(AsyncOpenAI(api_key="unused"), cwd=str(tmp_path), executor=ex)
        assert not ex.bridge_socket_path.exists(), "nothing listens until a turn, or start_tools"
        asyncio.run(start_tools(client))
        assert _call(ex.bridge_socket_path, "ping") == {"pong": True}
        bridge = client._bridge_cache["bridge"]
        asyncio.run(start_tools(client))
        assert client._bridge_cache["bridge"] is bridge, "started once, then kept"
        assert ex.skills_dir == (tmp_path / "skills").resolve()
        bridge.stop_thread()
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)
