# agentd/ptc.py
"""
Programmatic Tool Calling (PTC) - Code fence based tool execution.

Instead of using native JSON tool_calls, the LLM writes code in fenced blocks:
- ```bash:execute - Run a bash command
- ```filename.py:create - Create a Python script

The LLM discovers available tools by exploring the ./skills/ directory.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import subprocess
import time
import types
from contextlib import AsyncExitStack
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import AsyncIterator, Protocol, runtime_checkable

from openai.resources.chat.completions import Completions, AsyncCompletions
from openai.resources.responses import Responses, AsyncResponses
from openai.resources.embeddings import Embeddings, AsyncEmbeddings

import litellm
import litellm.utils as llm_utils

from agentd.conversation_logger import create_log
from agentd.tool_decorator import GLOBAL_TOOLS, SCHEMA_REGISTRY, FUNCTION_REGISTRY

logger = logging.getLogger(__name__)

MAX_LOOPS = 20
MAX_OUTPUT_TOKENS = 20_000  # outputs larger than this are truncated

# =============================================================================
# PTC Guidance (auto-injected into system prompt)
# =============================================================================

PTC_GUIDANCE = """You can execute code using fenced blocks:

To run bash:
```bash:execute
<command>
```

To run Python:
```python:execute
from lib.tools import some_function
result = some_function(arg="value")
print(result)
```

To create a file:
```filename.ext:create
<contents>
```

When writing multiple code fences:
- Back-to-back fences (no text between) execute in parallel
- If you write text between fences, only the first fence executes - wait for its result before continuing
- Never assume results of a command before seeing them

For conditional actions, use logic within a single fence:
- Bash: `grep -q "MARKER" file.txt && rm file.txt`
- Python: `if "MARKER" in open("file.txt").read(): os.remove("file.txt")`

Skills CLI (use from bash:execute):
- `skills list` - list available skills
- `skills frontmatter <skill>` - read skill metadata
- `skills read <skill>` - read full skill docs
- `skills run <skill> <script>` - run a skill script
"""


BASH_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": (
            "Execute a bash command in the working directory. "
            "Use `python -c` or skill scripts to call MCP tools via lib.tools."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Bash command to run"}
            },
            "required": ["command"],
        },
    },
}

BASH_TOOL_GUIDANCE = """You have access to a bash tool for executing commands in the working directory.

Skills are available in the ./skills/ directory:
- Run `skills list` to see available skills
- Run `skills read <skill>` to read skill documentation
- In Python scripts, import tools with: `from lib.tools import <function_name>`

Parallel tool calls are supported - you can call bash multiple times in one response when the commands are independent.
"""


_SKILLS_CLI_PY = '''\
#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# ///
"""Skills CLI - Run skill scripts with auto-configured imports.

Usage:
  skills list
  skills frontmatter <skill>
  skills read <skill>
  skills run <skill> <script> [args...]
  skills exec          # reads Python from stdin
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SKILLS_DIR = Path(__file__).parent


def _pythonpath() -> str:
    """Build PYTHONPATH with skills root and all skill script dirs."""
    paths = [str(SKILLS_DIR)]
    for entry in sorted(SKILLS_DIR.iterdir()):
        if entry.is_dir() and not entry.name.startswith("."):
            scripts = entry / "scripts"
            if scripts.is_dir():
                paths.append(str(scripts))
    existing = os.environ.get("PYTHONPATH", "")
    return ":".join(paths) + (f":{existing}" if existing else "")


def cmd_list(_args):
    for entry in sorted(SKILLS_DIR.iterdir()):
        if entry.is_dir() and not entry.name.startswith(".") and (entry / "SKILL.md").exists():
            print(entry.name)


def cmd_frontmatter(args):
    if not args:
        sys.exit("Usage: skills frontmatter <skill-name>")
    skill_md = SKILLS_DIR / args[0] / "SKILL.md"
    if not skill_md.exists():
        sys.exit(f"Not found: {skill_md}")
    text = skill_md.read_text()
    if text.startswith("---"):
        end = text.find("---", 3)
        if end != -1:
            print(text[: end + 3])
            return
    sys.exit("No frontmatter found")


def cmd_read(args):
    if not args:
        sys.exit("Usage: skills read <skill-name>")
    skill_md = SKILLS_DIR / args[0] / "SKILL.md"
    if not skill_md.exists():
        sys.exit(f"Not found: {skill_md}")
    print(skill_md.read_text())


def cmd_run(args):
    if len(args) < 2:
        sys.exit("Usage: skills run <skill-name> <script> [args...]")
    script = SKILLS_DIR / args[0] / "scripts" / args[1]
    if not script.exists():
        script = SKILLS_DIR / args[0] / args[1]
    if not script.exists():
        sys.exit(f"Script not found: {SKILLS_DIR / args[0] / 'scripts' / args[1]}")
    env = {**os.environ, "PYTHONPATH": _pythonpath()}
    result = subprocess.run([sys.executable, str(script)] + list(args[2:]), env=env)
    sys.exit(result.returncode)


def cmd_exec(_args):
    """Execute Python from stdin with auto-configured imports."""
    code = sys.stdin.read()
    with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
        f.write(code)
        tmp = f.name
    try:
        env = {**os.environ, "PYTHONPATH": _pythonpath()}
        result = subprocess.run([sys.executable, tmp], env=env)
        sys.exit(result.returncode)
    finally:
        Path(tmp).unlink(missing_ok=True)


COMMANDS = {
    "list": cmd_list,
    "frontmatter": cmd_frontmatter,
    "read": cmd_read,
    "run": cmd_run,
    "exec": cmd_exec,
}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(f"Usage: skills <{'|'.join(COMMANDS)}> [args...]")
        sys.exit(1)
    COMMANDS[sys.argv[1]](sys.argv[2:])


if __name__ == "__main__":
    main()
'''

_SKILLS_EXEC = '''\
#!/bin/sh
exec python3 "$(dirname "$0")/cli.py" "$@"
'''

_SKILLS_PYPROJECT_TOML = '''\
[project]
name = "skills"
version = "0.1.0"
requires-python = ">=3.10"
dependencies = []

[project.scripts]
skills = "cli:main"

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build]
include = ["cli.py"]
'''


def _parse_skill_frontmatter(skill_md_path: Path) -> dict | None:
    """Parse YAML frontmatter from a SKILL.md file."""
    try:
        text = skill_md_path.read_text()
        if not text.startswith('---'):
            return None
        end = text.find('---', 3)
        if end == -1:
            return None
        import yaml
        return yaml.safe_load(text[3:end])
    except Exception:
        return None


# A tool list longer than this (characters) has each tool's first sentence only: many
# tools' whole descriptions don't leave a small model's context room for anything else.
MANIFEST_CHARS = 20_000


def _first_sentence(desc: str, most: int = 160) -> str:
    text = ' '.join(desc.split('\n\n')[0].split())
    m = re.match(r'(.+?[.!?])(?:\s|$)', text)
    text = m.group(1) if m else text
    return text if len(text) <= most else text[:most - 1].rstrip() + '…'


def generate_tool_manifest(all_tools: dict[str, dict], skills_dir: Path = None) -> str:
    """Generate a compact tool manifest for system prompt injection.

    Scans skills_dir for all skills (SKILL.md) and lists all tool functions: with their
    whole descriptions, or over MANIFEST_CHARS their first sentences.
    """
    lines = []

    # Discover all skills from the skills directory (AgentSkills XML spec)
    if skills_dir and skills_dir.exists():
        skill_entries = []
        for entry in sorted(skills_dir.iterdir()):
            if not entry.is_dir() or entry.name == 'lib':
                continue
            skill_md = entry / 'SKILL.md'
            if not skill_md.exists():
                continue
            meta = _parse_skill_frontmatter(skill_md)
            name = meta.get('name', entry.name) if meta else entry.name
            desc = meta.get('description', '') if meta else ''
            location = str(skill_md.resolve())
            # Discover scripts in scripts/ directory
            scripts_dir = entry / 'scripts'
            scripts = []
            if scripts_dir.is_dir():
                scripts = sorted(
                    f.name for f in scripts_dir.iterdir()
                    if f.is_file() and f.suffix in ('.py', '.sh') and not f.name.startswith('_')
                )
            skill_entries.append((name, desc, location, scripts))

        if skill_entries:
            from html import escape
            lines.append("")
            lines.append("<available_skills>")
            for name, desc, location, scripts in skill_entries:
                lines.append(f"  <skill>")
                lines.append(f"    <name>{escape(name)}</name>")
                lines.append(f"    <description>{escape(desc)}</description>")
                lines.append(f"    <location>{escape(location)}</location>")
                if scripts:
                    lines.append(f"    <scripts>{', '.join(escape(s) for s in scripts)}</scripts>")
                lines.append(f"  </skill>")
            lines.append("</available_skills>")

    # List all tool functions (from MCP servers and @tool)
    if all_tools:
        tools = []
        for name, schema in all_tools.items():
            if 'function' in schema:
                fn = schema['function']
                params = fn.get('parameters', {}).get('properties', {})
                required = fn.get('parameters', {}).get('required', [])
                desc = fn.get('description', '')
            else:
                params = schema.get('parameters', {}).get('properties', {})
                required = schema.get('parameters', {}).get('required', [])
                desc = schema.get('description', '')

            args = []
            for param, info in params.items():
                type_hint = _python_type(info.get('type', 'string'))
                if param in required:
                    args.append(f"{param}: {type_hint}")
                else:
                    args.append(f"{param}: {type_hint} = None")
            sig = ", ".join(args)

            tools.append((f"- `{name}({sig})` - ", desc))
        lines += ["", "## Available Tools", "", "Import: `from lib.tools import <name>`", ""]
        if sum(len(sig) + len(desc) for sig, desc in tools) > MANIFEST_CHARS:
            lines[-1:] = ["Each is described here by its first sentence. Before you use one, read the rest: "
                          "`python -c 'from lib.tools import NAME; help(NAME)'`", ""]
            tools = [(sig, _first_sentence(desc)) for sig, desc in tools]
        lines += [sig + desc for sig, desc in tools]

    if not lines:
        return ""

    return "\n".join(lines)


def _inject_ptc_guidance(messages: list, tool_manifest: str = "") -> list:
    """Inject PTC guidance into system message or prepend one."""
    guidance = PTC_GUIDANCE + tool_manifest
    messages = list(messages)  # copy
    if messages and messages[0].get("role") == "system":
        messages[0] = {
            **messages[0],
            "content": messages[0]["content"] + "\n\n" + guidance
        }
    else:
        messages.insert(0, {"role": "system", "content": guidance})
    return messages


def _inject_ptc_guidance_responses(input_data: list | str, tool_manifest: str = "") -> list:
    """Inject PTC guidance for Responses API input format."""
    guidance = PTC_GUIDANCE + tool_manifest
    if isinstance(input_data, str):
        return [
            {"role": "system", "content": guidance},
            {"role": "user", "content": input_data}
        ]

    input_list = list(input_data)  # copy
    if input_list and input_list[0].get("role") == "system":
        input_list[0] = {
            **input_list[0],
            "content": input_list[0]["content"] + "\n\n" + guidance
        }
    else:
        input_list.insert(0, {"role": "system", "content": guidance})
    return input_list


def _inject_bash_tool_guidance(messages: list, tool_manifest: str = "") -> list:
    """Inject bash tool guidance into system message or prepend one."""
    guidance = BASH_TOOL_GUIDANCE + tool_manifest
    messages = list(messages)  # copy
    if messages and messages[0].get("role") == "system":
        messages[0] = {
            **messages[0],
            "content": messages[0]["content"] + "\n\n" + guidance
        }
    else:
        messages.insert(0, {"role": "system", "content": guidance})
    return messages


# =============================================================================
# Code Fence Parser
# =============================================================================

@dataclass
class CodeFence:
    """Represents a parsed code fence from LLM response."""
    fence_type: str   # "bash" or filename like "script.py"
    action: str       # "execute" or "create"
    content: str      # The code inside the fence


# Import OpenAI event types for emitting code execution events
from openai.types.responses import ResponseOutputItemDoneEvent, ResponseCodeInterpreterToolCall
from openai.types.responses.response_code_interpreter_tool_call import OutputLogs

from typing import Iterator, Generator, Any

# =============================================================================
# Display Events - Clean events for UI consumption
# =============================================================================

@dataclass
class TextDelta:
    """Text to display from LLM response."""
    type: str = "text_delta"
    text: str = ""


@dataclass
class CodeExecution:
    """Code that was executed with its output."""
    type: str = "code_execution"
    code: str = ""      # First line is fence_type (bash, python, etc)
    output: str = ""
    status: str = "completed"  # "completed" or "failed"


@dataclass
class TurnEnd:
    """Marks the end of a response turn."""
    type: str = "turn_end"


class _StreamBuffer:
    """Internal buffer for processing stream into display events."""

    FENCE_START = re.compile(r'```[\w./_-]+:\w+\n')
    FENCE_FULL = re.compile(r'```[\w./_-]+:\w+\n.*?```', re.DOTALL)

    def __init__(self):
        self.buffer = ""
        self.pos = 0

    def add(self, text: str) -> str | None:
        """Add text, return safe text to display (or None)."""
        self.buffer += text
        return self._get_safe_text()

    def _get_safe_text(self) -> str | None:
        """Get text that's safe to display (not inside a fence)."""
        unprinted = self.buffer[self.pos:]

        # Check for fence start
        match = self.FENCE_START.search(unprinted)
        if match:
            safe = unprinted[:match.start()]
            if safe:
                self.pos += len(safe)
                return safe
            return None

        # Check for partial fence at end (hold back)
        for i in range(min(20, len(unprinted)), 0, -1):
            if unprinted[-i:].startswith('`'):
                safe = unprinted[:-i]
                if safe:
                    self.pos += len(safe)
                    return safe
                return None

        # All safe
        if unprinted:
            self.pos = len(self.buffer)
            return unprinted
        return None

    def skip_fence(self):
        """Skip past a complete fence in buffer."""
        unprinted = self.buffer[self.pos:]
        match = self.FENCE_FULL.search(unprinted)
        if match:
            self.pos += match.end()

    def flush(self) -> str | None:
        """Flush remaining text."""
        unprinted = self.buffer[self.pos:]
        if unprinted:
            self.pos = len(self.buffer)
            return unprinted
        return None

    def reset(self) -> str | None:
        """Flush remaining content and reset for new turn."""
        remaining = self.flush()
        self.buffer = ""
        self.pos = 0
        return remaining


def _process_stream_event(event, buf: '_StreamBuffer') -> list:
    """Translate one raw stream event into a list of display events.

    Shared body for both the sync (display_events) and async
    (display_events_async) consumers.
    """
    out: list = []
    event_type = getattr(event, 'type', None)

    if event_type == 'response.output_text.delta':
        delta = getattr(event, 'delta', '')
        safe_text = buf.add(delta)
        if safe_text:
            out.append(TextDelta(text=safe_text))

    elif event_type == 'response.output_item.done':
        item = getattr(event, 'item', None)
        if item and getattr(item, 'type', None) == 'code_interpreter_call':
            buf.skip_fence()
            output = ""
            if item.outputs:
                for o in item.outputs:
                    if hasattr(o, 'logs') and o.logs:
                        output += o.logs
            out.append(CodeExecution(
                code=item.code,  # includes fence_type\n prefix
                output=output,
                status=item.status,
            ))

    elif event_type == 'response.created':
        remaining = buf.reset()
        if remaining:
            out.append(TextDelta(text=remaining))

    elif event_type == 'response.completed':
        remaining = buf.flush()
        if remaining:
            out.append(TextDelta(text=remaining))
        out.append(TurnEnd())

    elif hasattr(event, 'choices') and event.choices:
        # Chat-completion chunk (from _handle_ptc_streaming). The
        # responses-API translation in litellm has a known bug that drops
        # the leading content of the first text delta, so consumers can
        # opt into the chat-completion API and we adapt its chunk shape
        # here. End-of-stream is signaled by finish_reason being set.
        choice = event.choices[0]
        delta = getattr(choice, 'delta', None)
        content = getattr(delta, 'content', None) if delta else None
        if content:
            safe_text = buf.add(content)
            if safe_text:
                out.append(TextDelta(text=safe_text))
        if getattr(choice, 'finish_reason', None):
            remaining = buf.flush()
            if remaining:
                out.append(TextDelta(text=remaining))
            out.append(TurnEnd())

    return out


def display_events(stream) -> Generator[TextDelta | CodeExecution | TurnEnd, None, None]:
    """
    Wrap a PTC stream to yield clean display events.

    Handles buffering so text and code execution don't overlap.

    Usage:
        stream = client.responses.create(model=..., input=..., stream=True)
        for event in display_events(stream):
            if event.type == "text_delta":
                print(event.text, end="", flush=True)
            elif event.type == "code_execution":
                print(f"\\n$ {event.code}")
                print(event.output)
            elif event.type == "turn_end":
                print()
    """
    buf = _StreamBuffer()
    for event in stream:
        for out in _process_stream_event(event, buf):
            yield out


async def display_events_async(stream):
    """
    Async counterpart to ``display_events``. Use with AsyncOpenAI so tool
    execution (which can take seconds-to-minutes) doesn't park the asyncio
    event loop.

    Usage:
        client = AsyncOpenAI()  # patched via patch_openai_with_ptc
        stream = await client.chat.completions.create(model=..., messages=..., stream=True)
        async for event in display_events_async(stream):
            ...
    """
    buf = _StreamBuffer()
    async for event in stream:
        for out in _process_stream_event(event, buf):
            yield out


def _make_execution_event(
    fence_type: str,
    code: str,
    output: str,
    sequence_number: int,
    output_index: int = 0,
    status: str = "completed",
    item_id: str | None = None,
    container_id: str = "ptc",
) -> ResponseOutputItemDoneEvent:
    """Create an OpenAI-compatible code execution event.

    Used for PTC code fences and for harness tool calls (``container_id``
    names the harness): either way the work already ran in the sandbox.
    """
    # Prefix code with fence_type on first line so display_events can parse it
    prefixed_code = f"{fence_type}\n{code}"
    tool_call = ResponseCodeInterpreterToolCall(
        id=item_id or f"{container_id}_{sequence_number}",
        code=prefixed_code,
        container_id=container_id,
        status=status,
        type="code_interpreter_call",
        outputs=[OutputLogs(logs=output, type="logs")] if output else []
    )
    return ResponseOutputItemDoneEvent(
        item=tool_call,
        output_index=output_index,
        sequence_number=sequence_number,
        type="response.output_item.done"
    )


def _parse_xml_function_calls(content: str) -> list[CodeFence]:
    """
    Parse XML function_calls format that Claude sometimes uses.

    Supports:
    <function_calls>
    <invoke name="bash:execute">
    <parameter name="command">ls -la</parameter>
    </invoke>
    </function_calls>

    Returns list of CodeFence objects.
    """
    fences = []

    # Pattern for invoke blocks with name="type:action"
    invoke_pattern = r'<invoke\s+name="(\w+(?:\.\w+)?):(\w+)"[^>]*>(.*?)</invoke>'
    invoke_matches = re.findall(invoke_pattern, content, re.DOTALL)

    for fence_type, action, invoke_content in invoke_matches:
        # Extract parameter content - could be named "command" or just raw content
        param_pattern = r'<parameter[^>]*>(.*?)</parameter>'
        param_match = re.search(param_pattern, invoke_content, re.DOTALL)
        if param_match:
            fence_content = param_match.group(1).strip()
        else:
            # Fallback: use raw content between tags
            fence_content = invoke_content.strip()

        if fence_content:
            fences.append(CodeFence(
                fence_type=fence_type,
                action=action.lower(),
                content=fence_content
            ))

    return fences


def parse_code_fences(content: str) -> list[CodeFence]:
    """
    Parse code execution blocks from LLM response.

    Supports two formats:
    1. Code fences: ```bash:execute ... ```
    2. XML function calls: <invoke name="bash:execute">...</invoke>

    Returns list of CodeFence objects in order of appearance.
    """
    fences = []

    # Pattern 1: ```type:action\ncontent```
    fence_pattern = r'```([\w./_-]+):(\w+)\n(.*?)```'
    fence_matches = re.findall(fence_pattern, content, re.DOTALL)

    for fence_type, action, fence_content in fence_matches:
        fences.append(CodeFence(
            fence_type=fence_type,
            action=action.lower(),
            content=fence_content.strip()
        ))

    # Pattern 2: XML function_calls format
    xml_fences = _parse_xml_function_calls(content)
    fences.extend(xml_fences)

    return fences


def extract_complete_fence(buffer: str) -> CodeFence | None:
    """
    Extract the first complete fence from buffer for streaming.
    Returns None if no complete fence found.
    """
    # Try code fence format first
    fence_pattern = r'```([\w./_-]+):(\w+)\n(.*?)```'
    match = re.search(fence_pattern, buffer, re.DOTALL)
    if match:
        return CodeFence(
            fence_type=match.group(1),
            action=match.group(2).lower(),
            content=match.group(3).strip()
        )

    # Try XML format
    xml_fences = _parse_xml_function_calls(buffer)
    if xml_fences:
        return xml_fences[0]

    return None


def remove_fence_from_buffer(buffer: str, fence: CodeFence) -> str:
    """Remove the first occurrence of a fence from the buffer."""
    # Try code fence format
    fence_pattern = r'```' + re.escape(fence.fence_type) + r':' + re.escape(fence.action) + r'\n.*?```'
    new_buffer = re.sub(fence_pattern, '', buffer, count=1, flags=re.DOTALL)
    if new_buffer != buffer:
        return new_buffer

    # Try XML format
    xml_pattern = r'<invoke\s+name="' + re.escape(fence.fence_type) + r':' + re.escape(fence.action) + r'"[^>]*>.*?</invoke>'
    return re.sub(xml_pattern, '', buffer, count=1, flags=re.DOTALL)


def strip_content_after_fences(content: str) -> str:
    """
    Strip potentially hallucinated content after code fences.

    Rules:
    - If text exists between fences: keep only up to end of first fence
    - If no text between fences: keep up to end of last fence
    - Always strip text after the final fence

    Handles both code fence (```type:action...```) and XML invoke formats.
    """
    # Patterns for both formats
    code_fence_pattern = r'```\w+(?:\.\w+)?:\w+\n.*?```'
    xml_pattern = r'<invoke\s+name="\w+(?:\.\w+)?:\w+"[^>]*>.*?</invoke>'

    # Find all fence matches with their positions
    fence_matches = []
    for match in re.finditer(code_fence_pattern, content, re.DOTALL):
        fence_matches.append((match.start(), match.end()))
    for match in re.finditer(xml_pattern, content, re.DOTALL):
        fence_matches.append((match.start(), match.end()))

    if not fence_matches:
        return content  # No fences, return unchanged

    # Sort by start position
    fence_matches.sort(key=lambda x: x[0])

    # Check if there's non-whitespace text between any consecutive fences
    has_text_between = False
    for i in range(len(fence_matches) - 1):
        end_of_current = fence_matches[i][1]
        start_of_next = fence_matches[i + 1][0]
        between_text = content[end_of_current:start_of_next]
        if between_text.strip():
            has_text_between = True
            break

    if has_text_between:
        # Keep only up to end of first fence
        return content[:fence_matches[0][1]]
    else:
        # Keep up to end of last fence
        return content[:fence_matches[-1][1]]


# =============================================================================
# Executor Protocol & Implementations
# =============================================================================

@runtime_checkable
class Executor(Protocol):
    """Protocol for code execution backends."""

    def execute_bash(self, command: str, cwd: Path) -> tuple[str, int]:
        """Run bash command, return (output, exit_code)."""
        ...

    def execute_python(self, code: str, cwd: Path, pythonpath: Path | None = None) -> tuple[str, int]:
        """Run Python code, return (output, exit_code)."""
        ...

    def create_file(self, filename: str, content: str, cwd: Path) -> str:
        """Create file, return confirmation message."""
        ...


# =============================================================================
# Skill Generator - Creates skills from MCP tools and @tool functions
# =============================================================================

def _python_type(json_type: str) -> str:
    """Convert JSON schema type to Python type hint."""
    mapping = {
        'string': 'str',
        'integer': 'int',
        'number': 'float',
        'boolean': 'bool',
        'array': 'list',
        'object': 'dict'
    }
    return mapping.get(json_type, 'str')


def generate_tool_function(name: str, schema: dict) -> str:
    """Generate a Python function from tool schema."""
    # Handle both flat and nested schemas
    if 'function' in schema:
        fn = schema['function']
        params = fn.get('parameters', {}).get('properties', {})
        required = fn.get('parameters', {}).get('required', [])
        desc = fn.get('description', '')
    else:
        params = schema.get('parameters', {}).get('properties', {})
        required = schema.get('parameters', {}).get('required', [])
        desc = schema.get('description', '')

    # Build signature
    args = []
    for param, info in params.items():
        type_hint = _python_type(info.get('type', 'string'))
        if param in required:
            args.append(f"{param}: {type_hint}")
        else:
            args.append(f"{param}: {type_hint} = None")

    sig = ", ".join(args)
    call_args = ", ".join(f"{p}={p}" for p in params.keys())

    # Escape docstring
    desc_escaped = desc.replace('"""', '\\"\\"\\"')

    return f'''
def {name}({sig}) -> dict:
    """{desc_escaped}"""
    return _call("{name}", {call_args})
'''


def generate_tools_module(tools: dict[str, dict]) -> str:
    """Generate the complete tools.py module with all tool functions."""
    header = f'''"""Auto-generated tool bindings."""
import os
import json
import socket

# The MCP bridge's Unix socket (inside a sandbox: the sandbox-side endpoint).
_BRIDGE_SOCKET = os.environ.get('MCP_BRIDGE_SOCKET')


def _call_via_socket(socket_path: str, tool_name: str, data: bytes) -> dict:
    """Call tool via Unix socket using raw HTTP."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(socket_path)
        # Send HTTP request
        request = (
            f"POST /call/{{tool_name}} HTTP/1.1\\r\\n"
            f"Host: localhost\\r\\n"
            f"Content-Type: application/json\\r\\n"
            f"Content-Length: {{len(data)}}\\r\\n"
            f"Connection: close\\r\\n"
            f"\\r\\n"
        ).encode() + data
        sock.sendall(request)

        # Read response
        response = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            response += chunk

        # Parse HTTP response
        header_end = response.find(b"\\r\\n\\r\\n")
        if header_end == -1:
            return {{"error": "Invalid response"}}
        body = response[header_end + 4:]
        return json.loads(body)
    except Exception as e:
        return {{"error": str(e)}}
    finally:
        sock.close()


def _call(tool_name: str, **kwargs):
    """Call a tool via the MCP bridge's Unix socket."""
    # Filter out None values
    filtered = {{k: v for k, v in kwargs.items() if v is not None}}
    data = json.dumps(filtered).encode()
    if not _BRIDGE_SOCKET or not os.path.exists(_BRIDGE_SOCKET):
        return {{"error": "MCP bridge not available (MCP_BRIDGE_SOCKET is not set or missing)"}}
    return _call_via_socket(_BRIDGE_SOCKET, tool_name, data)

# --- Generated tool functions below ---
'''

    functions = []
    for name, schema in tools.items():
        functions.append(generate_tool_function(name, schema))

    return header + "\n".join(functions)


def _get_example_value(param_name: str, param_schema: dict) -> str:
    """Get an example value for a parameter, using schema hints or smart defaults."""
    # 1. Use 'examples' array if available (JSON Schema standard)
    if 'examples' in param_schema and param_schema['examples']:
        val = param_schema['examples'][0]
        return repr(val)

    # 2. Use 'default' if available
    if 'default' in param_schema:
        return repr(param_schema['default'])

    # 3. Use 'example' (singular, common in OpenAPI)
    if 'example' in param_schema:
        return repr(param_schema['example'])

    # 4. Fall back to smart defaults based on name/type
    param_type = param_schema.get('type', 'string')
    name_lower = param_name.lower()

    if param_type == 'string':
        if 'url' in name_lower:
            return '"https://example.com"'
        elif 'path' in name_lower:
            return '"/path/to/file"'
        elif 'content' in name_lower or 'text' in name_lower or 'body' in name_lower:
            return '"Hello, world!"'
        elif 'name' in name_lower:
            return '"example"'
        elif 'query' in name_lower:
            return '"search term"'
        else:
            return '"value"'
    elif param_type == 'integer' or param_type == 'number':
        if 'length' in name_lower or 'size' in name_lower or 'limit' in name_lower:
            return '1000'
        elif 'port' in name_lower:
            return '8080'
        else:
            return '10'
    elif param_type == 'boolean':
        return 'True'
    elif param_type == 'array':
        return '[]'
    elif param_type == 'object':
        return '{}'
    else:
        return '"value"'


def generate_example_file(tool_name: str, schema: dict) -> str:
    """Generate an example file showing how to call a tool."""
    # Handle both flat schema and nested {type: function, function: {...}} format
    if 'function' in schema:
        schema = schema['function']
    params = schema.get('parameters', {}).get('properties', {})
    required = schema.get('parameters', {}).get('required', [])

    # Build example args
    example_args = []
    for param_name, param_schema in params.items():
        example_val = _get_example_value(param_name, param_schema)
        example_args.append(f'{param_name}={example_val}')

    args_str = ', '.join(example_args) if example_args else ''
    desc = schema.get('description', f'Call the {tool_name} function')

    return f'''"""Example: {tool_name}

{desc}
"""
from lib.tools import {tool_name}

result = {tool_name}({args_str})
print(result)
'''


def generate_skill_md(skill_name: str, description: str, tools: list[str]) -> str:
    """Generate SKILL.md content for a skill directory (AgentSkills spec compliant)."""
    tools_list = "\n".join(f"- `{t}`" for t in tools)
    # Format skill name for frontmatter (lowercase, hyphens)
    formatted_name = skill_name.lower().replace('_', '-')

    first = tools[0] if tools else 'function_name'
    return f'''---
name: {formatted_name}
description: {description}
---

# {skill_name}

{description}

## Available Functions

{tools_list}

## How to invoke

Use the `skills` CLI — it's on PATH and handles imports for you. Do not
write your own `python -c` invocations against these functions.

Run a packaged example script:

```bash
skills run {formatted_name} {first}_example.py
```

Or pipe ad-hoc Python (the CLI sets up imports so `lib.tools` resolves):

```bash
skills exec <<'PY'
from lib.tools import {first}
print({first}())
PY
```

See the `scripts/` directory for the auto-generated examples.
'''


def _setup_skill_dir(skill_dir: Path, skill_name: str, tools: dict[str, dict], description: str = None):
    """Setup a single skill directory with SKILL.md and scripts/ (AgentSkills spec compliant)."""
    skill_dir.mkdir(exist_ok=True)
    scripts_dir = skill_dir / 'scripts'
    scripts_dir.mkdir(exist_ok=True)

    # Generate example scripts
    for tool_name, schema in tools.items():
        script_file = scripts_dir / f'{tool_name}_example.py'
        script_file.write_text(generate_example_file(tool_name, schema))
    for stale in scripts_dir.glob('*_example.py'):  # the example of a tool that's gone (renamed, removed)
        gone = stale.name[:-len('_example.py')]
        with contextlib.suppress(OSError, UnicodeDecodeError):
            if gone not in tools and stale.read_text().startswith(f'"""Example: {gone}\n'):
                stale.unlink()

    # Generate SKILL.md with frontmatter
    skill_md = generate_skill_md(
        skill_name,
        description or f'Tools from {skill_name}',
        list(tools.keys())
    )
    (skill_dir / 'SKILL.md').write_text(skill_md)


HOST_SKILL_MARK = '.host-skill'  # in a skill folder made for one host tool: the files written there
_HOST_SKILL_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,60}')
_ARG_TYPES = {'string': 'str', 'integer': 'int', 'number': 'float', 'array': 'json.loads', 'object': 'json.loads'}


def _function_schema(schema: dict) -> dict:
    return schema['function'] if 'function' in schema else schema


def generate_host_skill_script(tool_name: str, schema: dict) -> str:
    """The script of a host tool that is a skill of its own: its parameters as options,
    the call, what it returned (exit 1 when that's an error)."""
    fn = _function_schema(schema)
    params = fn.get('parameters', {}).get('properties', {})
    required = fn.get('parameters', {}).get('required', [])
    options = []
    for name, info in params.items():
        help_text = ' '.join(str(info.get('description', '')).split())
        if 'default' in info:
            help_text = f"{help_text} (default: {info['default']})".strip()
        help_text = help_text.replace('%', '%%')  # argparse formats its help
        flag = '--' + name.replace('_', '-')
        if info.get('type') == 'boolean':
            how = 'action=argparse.BooleanOptionalAction'
        else:
            how = f"type={_ARG_TYPES.get(info.get('type'), 'str')}"
            if info.get('enum'):
                how += f", choices={list(info['enum'])!r}"
            if name in required:
                how += ', required=True'
        options.append(f"parser.add_argument({flag!r}, dest={name!r}, {how}, help={help_text!r})")
    first = (str(fn.get('description', '')).strip().splitlines() or [f'Call {tool_name}.'])[0]
    return f'''"""{first.replace(chr(92), "").replace('"""', "'")}

Runs on the host: this script only calls it (lib.tools.{tool_name}).
"""
import argparse
import json
import sys

from lib.tools import {tool_name}

parser = argparse.ArgumentParser(description={first.replace('%', '%%')!r})
{chr(10).join(options)}
args = {{k: v for k, v in vars(parser.parse_args()).items() if v is not None}}
out = {tool_name}(**args)
print(out if isinstance(out, str) else json.dumps(out, indent=1, ensure_ascii=False, default=str))
sys.exit(1 if isinstance(out, dict) and out.get("error") else 0)
'''


def generate_host_skill_md(name: str, tool_name: str, schema: dict, skill: dict) -> str:
    """SKILL.md of a host tool that is a skill of its own."""
    fn = _function_schema(schema)
    params = fn.get('parameters', {}).get('properties', {})
    required = fn.get('parameters', {}).get('required', [])
    description = str(skill.get('description') or fn.get('description') or f'Runs {tool_name} on the host.').strip()
    lines, example = [], []
    for key, info in params.items():
        flag = '--' + key.replace('_', '-')
        about = [str(info.get('type', 'string')), 'required' if key in required else
                 (f"default {info['default']}" if 'default' in info else 'optional')]
        about += [f"one of {', '.join(map(str, info['enum']))}"] if info.get('enum') else []
        about += [f"{word} {info[limit]}" for limit, word in (('minimum', 'at least'), ('maximum', 'at most')) if limit in info]
        said = ' '.join(str(info.get('description', '')).split())
        lines.append(f"- `{flag}` ({', '.join(about)}){': ' + said if said else ''}")
        if key in required:
            example.append(flag if info.get('type') == 'boolean' else
                           f'{flag} "..."' if info.get('type', 'string') == 'string' else f'{flag} 1')
    notes = str(skill.get('notes') or '').strip()
    return f'''---
name: {name}
description: {json.dumps(' '.join(description.split()).replace('---', '--'), ensure_ascii=False)}
---

# {name}

{description}

## Usage

```bash
{' '.join(['skills run', name, tool_name + '.py', *example])}
```

{chr(10).join(lines) if lines else 'No parameters.'}

From Python (`skills exec`, or a script of yours): `from lib.tools import {tool_name}`.

It runs on the host. `scripts/{tool_name}.py` only calls it, and the files in this folder are
read-only, written again from the host: changing them changes nothing.
{chr(10) + notes + chr(10) if notes else ''}'''


def _write_if_changed(path: Path, text: str) -> None:
    """``text`` at ``path``, read-only: it's the host's to write, and an edit made in the
    sandbox fails rather than lasting until the next time it's written."""
    if not path.exists() or path.read_text() != text:
        path.unlink(missing_ok=True)  # read-only since it was written
        path.write_text(text)
    if path.stat().st_mode & 0o777 != 0o444:
        path.chmod(0o444)


def _setup_host_skill(skills_dir: Path, tool_name: str, schema: dict, skill: dict) -> str | None:
    """A host tool whose function says it's a skill of its own (``fn.skill``: ``name``, the
    folder; ``description`` and ``notes`` for its SKILL.md; ``files``, more to read there,
    text by relative path; all optional) gets ``skills/<name>/``: SKILL.md and
    ``scripts/<tool>.py``, which calls it with its parameters as options. Returns the
    folder's name, or None when it can't have one (the name is taken by a folder that isn't
    a host skill's: the tool stays in ``local``)."""
    name = str(skill.get('name') or tool_name)
    skill_dir = skills_dir / name
    if not _HOST_SKILL_NAME.fullmatch(name) or name in ('lib', 'local') or (
            skill_dir.exists() and not (skill_dir / HOST_SKILL_MARK).is_file()):
        logger.warning(f"skills/{name} isn't free for the host tool {tool_name}: it stays in skills/local")
        return None
    files = {rel: text for rel, text in (skill.get('files') or {}).items()
             if isinstance(text, str) and not Path(rel).is_absolute() and '..' not in Path(rel).parts
             and Path(rel).parts[:1] not in ((), ('scripts',), (HOST_SKILL_MARK,))}
    files |= {'SKILL.md': generate_host_skill_md(name, tool_name, schema, skill),
              f'scripts/{tool_name}.py': generate_host_skill_script(tool_name, schema)}
    try:
        was = set(json.loads((skill_dir / HOST_SKILL_MARK).read_text()).get('files') or [])
    except (OSError, ValueError, AttributeError):
        was = set()
    for rel in was - set(files):  # written before, not now
        if isinstance(rel, str) and not Path(rel).is_absolute() and '..' not in Path(rel).parts:
            (skill_dir / rel).unlink(missing_ok=True)
    for rel, text in files.items():
        (skill_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        _write_if_changed(skill_dir / rel, text)
    _write_if_changed(skill_dir / HOST_SKILL_MARK, json.dumps({'tool': tool_name, 'files': sorted(files)}))
    (skills_dir / 'local' / 'scripts' / f'{tool_name}_example.py').unlink(missing_ok=True)  # from before it had its own
    return name


def _clear_host_skills(skills_dir: Path, keep: set[str]) -> None:
    """Take away the folders of host skills that are no more (``keep``: the ones there are):
    the files written for them, and the folder when nothing else is in it."""
    for entry in skills_dir.iterdir():
        mark = entry / HOST_SKILL_MARK
        if entry.name in keep or not mark.is_file():
            continue
        try:
            files = json.loads(mark.read_text()).get('files') or []
        except (OSError, ValueError, AttributeError):
            files = []
        for rel in [f for f in files if isinstance(f, str) and '..' not in Path(f).parts and not Path(f).is_absolute()]:
            (entry / rel).unlink(missing_ok=True)
        mark.unlink(missing_ok=True)
        for folder in sorted((d for d in entry.rglob('*') if d.is_dir()), reverse=True) + [entry]:
            with contextlib.suppress(OSError):
                folder.rmdir()  # only when it's empty


def _setup_shared_lib(skills_dir: Path, all_tools: dict[str, dict]):
    """Setup the shared lib/ directory at skills root with all tool bindings."""
    lib_dir = skills_dir / 'lib'
    lib_dir.mkdir(exist_ok=True)

    tools_path = lib_dir / 'tools.py'
    init_path = lib_dir / '__init__.py'

    # Always write __init__.py - adds skill script dirs to sys.path
    # Must happen before the early-return below so it's never skipped
    init_content = '''"""Auto-generated skill library. Adds all skill directories to sys.path."""
import sys as _sys
import os as _os

# Add skills root and skill script directories to sys.path so imports work
# regardless of how the agent references them
_skills_dir = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in [_skills_dir, _os.path.dirname(_os.path.abspath(__file__))]:
    if _p not in _sys.path:
        _sys.path.insert(0, _p)
for _entry in _os.listdir(_skills_dir):
    _scripts = _os.path.join(_skills_dir, _entry, 'scripts')
    if _os.path.isdir(_scripts) and _scripts not in _sys.path:
        _sys.path.insert(0, _scripts)

from .tools import *
'''
    if not init_path.exists() or init_path.read_text() != init_content:
        init_path.write_text(init_content)

    # Generate lib/tools.py with ALL tools; only rewrite when it changed
    # (prevents StatReload triggering on every session).
    tools_py = generate_tools_module(all_tools)
    if not tools_path.exists() or tools_path.read_text() != tools_py:
        tools_path.write_text(tools_py)


def _setup_skills_cli(skills_dir: Path):
    """Write cli.py, skills executable, and pyproject.toml to the skills directory."""
    import stat

    cli_path = skills_dir / 'cli.py'
    if not cli_path.exists() or cli_path.read_text() != _SKILLS_CLI_PY:
        cli_path.write_text(_SKILLS_CLI_PY)

    exec_path = skills_dir / 'skills'
    if not exec_path.exists() or exec_path.read_text() != _SKILLS_EXEC:
        exec_path.write_text(_SKILLS_EXEC)
    # Always ensure execute permission (may be lost via file sync, copy, etc.)
    exec_path.chmod(exec_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    toml_path = skills_dir / 'pyproject.toml'
    if not toml_path.exists() or toml_path.read_text() != _SKILLS_PYPROJECT_TOML:
        toml_path.write_text(_SKILLS_PYPROJECT_TOML)


async def setup_skills_directory(
    skills_dir: Path,
    mcp_servers: list | None,
    server_cache: dict,
    bridge_socket_path: str | Path | None = None,
    bridge_cache: dict | None = None,
    exit_stack: AsyncExitStack | None = None,
    executor=None,
) -> tuple[dict[str, any], int | str, str]:
    """
    Setup the skills directory with tool bindings and start MCP bridge.

    Directory structure (AgentSkills spec compliant):
        skills/
          lib/                  # Shared - all tool bindings
            __init__.py
            tools.py
          <server_name>/        # One per MCP server
            SKILL.md            # With YAML frontmatter
            scripts/
              tool_example.py
          local/                # @tool decorated functions
            SKILL.md
            scripts/

    Args:
        bridge_socket_path: Path for Unix socket (preferred for sandboxed execution).
                           If set, uses Unix socket instead of TCP port.
        exit_stack: If provided, MCP servers will be entered as async context
                   managers for proper cleanup. The caller is responsible for
                   closing the exit stack when done.
        executor: The sandbox executor the skills are for: only its host tools
                  (``executor.tools``; default: every ``@tool``) are generated and
                  callable through the bridge, and it is told the skills dir.

    Returns:
        Tuple of (server_lookup dict, bridge socket path, tool_manifest)
    """
    from agentd.mcp_bridge import MCPBridge

    skills_dir.mkdir(parents=True, exist_ok=True)

    server_lookup = {}  # tool_name -> server connection
    all_tools = {}  # All tools for shared lib/tools.py
    skill_configs = []  # (skill_name, tools_dict, description) for each skill

    # Start MCP bridge (reuse if already running)
    # If MCP servers are present, use async mode so tool calls work properly
    if bridge_cache and 'bridge' in bridge_cache:
        bridge = bridge_cache['bridge']
        bridge_address = str(bridge.socket_path)
    else:
        if bridge_socket_path is None:
            raise ValueError("the MCP bridge needs a Unix socket path (executor.bridge_socket_path)")
        bridge = MCPBridge(socket_path=bridge_socket_path)
        if mcp_servers:
            # Use async start - bridge runs in same event loop as MCP connections
            bridge_address = await bridge.start_async()
        else:
            # No MCP servers - use thread mode for local tools
            bridge_address = bridge.start_in_thread()
        if bridge_cache is not None:
            bridge_cache['bridge'] = bridge
    if executor is not None:
        bridge.caller = executor  # tools called through this socket know which sandbox asked

    # 1) Collect tools from each MCP server
    if mcp_servers:
        for server in mcp_servers:
            if server.name not in server_cache:
                # Use context manager if exit_stack provided (proper cleanup)
                if exit_stack is not None:
                    await exit_stack.enter_async_context(server)
                else:
                    await server.connect()
                server_cache[server.name] = server
            conn = server_cache[server.name]

            # Collect tools for this server
            server_tools = {}
            tools = await conn.list_tools()
            for t in tools:
                tool_schema = {
                    'name': t.name,
                    'description': t.description or '',
                    'parameters': t.inputSchema if hasattr(t, 'inputSchema') else {'type': 'object', 'properties': {}}
                }
                server_tools[t.name] = tool_schema
                all_tools[t.name] = tool_schema  # Add to shared tools
                server_lookup[t.name] = conn
                bridge.register_server(t.name, conn)

            # Derive skill name from server
            skill_name = None

            # Check if this looks like an MCP stdio server with command args
            if hasattr(server, 'params'):
                params = server.params
                # params might be a dict or a StdioServerParameters object
                args = getattr(params, 'args', None) or (params.get('args', []) if isinstance(params, dict) else [])
                # Look for package name in args (e.g. "@modelcontextprotocol/server-everything")
                for arg in args:
                    if '/' in str(arg) and not str(arg).startswith('-'):
                        # Extract last component: "server-everything" -> "everything"
                        skill_name = str(arg).split('/')[-1]
                        skill_name = skill_name.replace('server-', '')
                        break

            # Fallback to server name
            if not skill_name:
                skill_name = server.name.split('/')[-1]
                skill_name = skill_name.replace('server-', '')

            # Remove any characters invalid for Python identifiers
            skill_name = ''.join(c if c.isalnum() or c == '_' else '_' for c in skill_name)
            skill_name = skill_name.strip('_')  # Remove leading/trailing underscores
            if not skill_name or skill_name[0].isdigit():
                skill_name = 'mcp_' + skill_name  # Ensure valid identifier

            skill_configs.append((skill_name, server_tools, f'MCP tools from {server.name}'))

    # 2) Collect host tools: the executor's set (default: @tool decorated functions).
    # The bridge gets exactly these, so a call to any other is refused.
    tools = getattr(executor, 'tools', None)
    tools = tools if tools is not None else GLOBAL_TOOLS
    bridge.local_tools = {}
    host_skills = set()  # the tools that are a skill of their own (fn.skill): a folder each
    if tools.schemas:
        local_tools = {}
        for name, schema in tools.schemas.items():
            all_tools[name] = schema  # Add to shared tools
            bridge.register_local_tool(name, tools.functions[name])
            skill = getattr(tools.functions[name], 'skill', None)
            own = _setup_host_skill(skills_dir, name, schema, skill) if isinstance(skill, dict) else None
            if own:
                host_skills.add(own)
            else:
                local_tools[name] = schema

        if local_tools:
            skill_configs.append(('local', local_tools, 'Locally registered Python tools'))
    _clear_host_skills(skills_dir, host_skills)

    # 3) Create shared lib/ with ALL tools
    if all_tools:
        _setup_shared_lib(skills_dir, all_tools)

    # 4) Create each skill directory (without lib/)
    for skill_name, tools, description in skill_configs:
        skill_dir = skills_dir / skill_name
        _setup_skill_dir(skill_dir, skill_name, tools, description)

    # 5) Always create local/scripts/ as a workspace for agent-created scripts
    local_scripts = skills_dir / 'local' / 'scripts'
    local_scripts.mkdir(parents=True, exist_ok=True)

    # 5b) Write CLI helper (cli.py + pyproject.toml)
    _setup_skills_cli(skills_dir)

    # 5c) Tell sandbox executors where the skills dir is (they put it on the
    # sandbox's PATH and share it if it is outside the workspace)
    if executor is not None and hasattr(executor, 'skills_dir'):
        executor.skills_dir = Path(skills_dir).resolve()
    else:
        os.environ['PTC_SKILLS_DIR'] = str(skills_dir)

    # 6) Generate tool manifest for system prompt injection
    tool_manifest = generate_tool_manifest(all_tools, skills_dir)

    logger.info(f"Setup {len(skill_configs)} skill(s) at {skills_dir}")
    logger.info(f"Shared lib/ contains {len(all_tools)} tools")
    logger.info(f"MCP Bridge running on unix://{bridge_address}")
    return server_lookup, bridge_address, tool_manifest


def set_bridge_env(bridge_address: str | Path) -> None:
    """Point skills code run on the host at the MCP bridge's Unix socket.

    Sandbox executors override this inside the sandbox (their sandbox-side
    endpoint), so it only matters for code run directly on the host.
    """
    os.environ['MCP_BRIDGE_SOCKET'] = str(bridge_address)


# =============================================================================
# PTC Conversation Loop
# =============================================================================

def _run_async(coro):
    """Run an async coroutine from sync context."""
    return asyncio.new_event_loop().run_until_complete(coro)


def _sync_generator_wrapper(async_gen_or_coro):
    """Wrap an async generator for synchronous iteration.

    Uses a persistent event loop in a background thread so that
    aiohttp servers (like MCP bridge) keep running between iterations.
    If the consumer stops iterating early (``break``, an exception, or
    ``close()``), the background run is cancelled and the async generator
    closed, so whatever it drives (a harness in the sandbox, an LLM loop)
    stops too instead of running on unobserved.

    Handles both:
    - Async generators directly
    - Coroutines that return async generators (need to await first)
    """
    import threading
    import queue
    import inspect
    from contextlib import aclosing

    result_queue = queue.Queue()
    cleanup_queue = queue.Queue()
    state: dict = {}
    started = threading.Event()

    def run_loop():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def iterate():
            try:
                # Handle coroutine that returns async generator
                gen = async_gen_or_coro
                if inspect.iscoroutine(gen):
                    gen = await gen

                async with aclosing(gen):
                    async for item in gen:
                        result_queue.put(('item', item))
                result_queue.put(('done', None))
            except asyncio.CancelledError:
                return  # the consumer went away; aclosing has cleaned up
            except Exception as e:
                result_queue.put(('error', e))

            # Wait (without blocking the loop) for the consumer to finish
            # before closing the loop, so MCP connections shut down cleanly.
            await loop.run_in_executor(None, _wait_quietly, cleanup_queue, 5)

        task = loop.create_task(iterate())
        state["loop"], state["task"] = loop, task
        started.set()
        try:
            loop.run_until_complete(task)
        except asyncio.CancelledError:
            pass
        finally:
            loop.close()

    thread = threading.Thread(target=run_loop, daemon=True)
    thread.start()
    started.wait()

    finished = False
    try:
        while True:
            kind, value = result_queue.get()
            if kind == 'item':
                yield value
            elif kind == 'done':
                finished = True
                break
            elif kind == 'error':
                finished = True
                raise value
    finally:
        if not finished:
            state["loop"].call_soon_threadsafe(state["task"].cancel)
        # Signal cleanup can proceed
        cleanup_queue.put(True)
        thread.join(timeout=15)


def _wait_quietly(q, timeout: float) -> None:
    import queue

    try:
        q.get(timeout=timeout)
    except queue.Empty:
        pass


def _extract_content(response, provider: str) -> str:
    """Extract message content from response (provider-agnostic)."""
    if provider == 'openai':
        return response.choices[0].message.content or ""
    else:
        # LiteLLM returns dict
        return response['choices'][0]['message']['content'] or ""


def _truncate_output(output: str, max_tokens: int = MAX_OUTPUT_TOKENS) -> str:
    """Truncate output if it exceeds max_tokens (estimated at 4 chars/token)."""
    max_chars = max_tokens * 4
    if len(output) <= max_chars:
        return output
    actual_tokens = len(output) // 4
    return (
        f"[OUTPUT TRUNCATED: ~{actual_tokens:,} estimated tokens exceeded the {max_tokens:,} token limit. "
        "Redirect large output to a file instead (e.g. command > output.txt).]"
    )


def _format_results(results: list[tuple[CodeFence, str]]) -> str:
    """Format execution results for injection back into conversation."""
    formatted = []
    for fence, output in results:
        if fence.action == 'execute':
            safe_output = _truncate_output(output)
            formatted.append(f"```\n$ {fence.content if fence.fence_type == 'bash' else f'python {fence.fence_type}'}\n{safe_output}\n```")
        else:
            formatted.append(f"Created file: {fence.fence_type}")
    return "Execution results:\n" + "\n\n".join(formatted)


async def _handle_ptc_call(
    self,
    args,
    model: str,
    messages: list,
    mcp_servers: list | None,
    cwd: Path,
    executor: Executor,
    kwargs: dict,
    async_mode: bool,
    orig_fn_sync,
    orig_fn_async,
    server_cache: dict,
    bridge_cache: dict | None = None,
    skills_dir_override: Path | None = None
):
    """Handle PTC call with multi-provider support."""
    # Detect provider
    _, provider, api_key, _ = llm_utils.get_llm_provider(model)

    # Check if executor needs Unix socket for MCP bridge (e.g., sandboxed executors)
    bridge_socket_path = getattr(executor, 'bridge_socket_path', None)

    # Setup skills directory and get server lookup
    skills_dir = skills_dir_override or (cwd / 'skills')
    server_lookup, bridge_address, tool_manifest = await setup_skills_directory(
        skills_dir, mcp_servers, server_cache,
        bridge_socket_path=bridge_socket_path,
        bridge_cache=bridge_cache, executor=executor
    )

    # Set environment variables for executor
    set_bridge_env(bridge_address)

    # Clean kwargs - remove PTC-specific params
    clean_kwargs = {k: v for k, v in kwargs.items()
                    if k not in ('mcp_servers', 'mcp_strict', 'ptc_enabled', 'cwd')}

    # Inject PTC guidance with tool manifest
    current_messages = _inject_ptc_guidance(messages, tool_manifest)

    clog = create_log("ptc", model)
    if clog:
        for msg in current_messages:
            clog.message(msg.get("role", ""), msg.get("content", ""))

    loop_count = 0
    while loop_count < MAX_LOOPS:
        loop_count += 1

        # Call LLM (NO tools parameter - just plain completion)
        if provider == 'openai':
            if async_mode:
                response = await orig_fn_async(
                    self, *args,
                    model=model,
                    messages=current_messages,
                    **clean_kwargs
                )
            else:
                response = orig_fn_sync(
                    self, *args,
                    model=model,
                    messages=current_messages,
                    **clean_kwargs
                )
        else:
            # Use LiteLLM for non-OpenAI providers, with auto-fallback to the
            # `claude` CLI (tools disabled; inside the sandbox with a
            # sandbox executor) for Claude models when no API key is set. Pass
            # cwd/executor so that route runs in the right place.
            from agentd.llm_dispatch import smart_acompletion, smart_completion
            if async_mode:
                response = await smart_acompletion(
                    model=model,
                    messages=current_messages,
                    api_key=api_key,
                    cwd=cwd,
                    executor=executor,
                    **clean_kwargs
                )
            else:
                response = smart_completion(
                    model=model,
                    messages=current_messages,
                    api_key=api_key,
                    cwd=cwd,
                    executor=executor,
                    **clean_kwargs
                )

        content = _extract_content(response, provider)
        if clog: clog.message("assistant", content)
        fences = parse_code_fences(content)

        if not fences:
            if clog: clog.end(loop_count)
            return response  # No code fences = done

        logger.info(f"Found {len(fences)} code fences to execute")

        # Execute each fence
        # Execute fences
        # Use async execution if MCP servers are present (keeps loop running for callbacks)
        results = []
        for fence in fences:
            fence_name = f"{fence.fence_type}:{fence.action}"
            if fence.action == 'execute':
                if clog: clog.tool_call("code_fence", fence_name, fence.content)
                t0 = time.time()
                if fence.fence_type == 'bash':
                    # Bash runs in user's cwd
                    if mcp_servers:
                        output, code = await executor.execute_bash_async(fence.content, cwd)
                    else:
                        output, code = executor.execute_bash(fence.content, cwd)
                else:
                    # Python runs in skills_dir so imports work
                    if mcp_servers:
                        output, code = await executor.execute_python_async(fence.content, cwd, pythonpath=skills_dir)
                    else:
                        output, code = executor.execute_python(fence.content, cwd, pythonpath=skills_dir)
                dur = int((time.time() - t0) * 1000)
                if clog: clog.tool_result("code_fence", fence_name, output, duration_ms=dur)
                results.append((fence, output))
                logger.info(f"Executed {fence.fence_type}: exit_code={code}")
            elif fence.action == 'create':
                if clog: clog.tool_call("code_fence", fence_name, fence.content)
                t0 = time.time()
                # Files created in skills_dir
                msg = executor.create_file(fence.fence_type, fence.content, skills_dir)
                dur = int((time.time() - t0) * 1000)
                if clog: clog.tool_result("code_fence", fence_name, msg, duration_ms=dur)
                results.append((fence, msg))
                logger.info(f"Created file: {fence.fence_type}")

        # Append assistant message (stripped of hallucinations) + execution results
        stripped_content = strip_content_after_fences(content)
        current_messages.append({"role": "assistant", "content": stripped_content})
        results_text = _format_results(results)
        current_messages.append({"role": "user", "content": results_text})
        if clog: clog.message("user", results_text)

    if clog: clog.end(loop_count)
    logger.warning(f"Reached max loops ({MAX_LOOPS})")
    return response


async def _handle_ptc_streaming(
    self,
    args,
    model: str,
    messages: list,
    mcp_servers: list | None,
    cwd: Path,
    executor: Executor,
    kwargs: dict,
    async_mode: bool,
    orig_fn_sync,
    orig_fn_async,
    server_cache: dict,
    bridge_cache: dict | None = None,
    skills_dir_override: Path | None = None
):
    """Handle streaming PTC call with sequential fence execution."""
    # Detect provider
    _, provider, api_key, _ = llm_utils.get_llm_provider(model)

    # Check if executor needs Unix socket for MCP bridge
    bridge_socket_path = getattr(executor, 'bridge_socket_path', None)

    # Clean kwargs
    clean_kwargs = {k: v for k, v in kwargs.items()
                    if k not in ('mcp_servers', 'mcp_strict', 'ptc_enabled', 'cwd', 'stream')}
    clean_kwargs['stream'] = True

    skills_dir = skills_dir_override or (cwd / 'skills')
    current_messages = None

    async def stream_with_execution():
        """Generator that manages MCP lifecycle via AsyncExitStack."""
        async with AsyncExitStack() as exit_stack:
            # Setup skills directory with exit stack for proper MCP cleanup
            server_lookup, bridge_address, tool_manifest = await setup_skills_directory(
                skills_dir, mcp_servers, server_cache,
                bridge_socket_path=bridge_socket_path,
                bridge_cache=bridge_cache, exit_stack=exit_stack, executor=executor
            )

            # Set environment variables for executor
            set_bridge_env(bridge_address)

            nonlocal current_messages
            # Inject PTC guidance with tool manifest (after setup so manifest is available)
            current_messages = _inject_ptc_guidance(messages, tool_manifest)

            clog = create_log("ptc_stream", model)
            if clog:
                for msg in current_messages:
                    clog.message(msg.get("role", ""), msg.get("content", ""))

            loop_count = 0
            seq_num = 0
            while loop_count < MAX_LOOPS:
                loop_count += 1
                buffer = ""
                executed_fences = []

                # Get stream
                if provider == 'openai':
                    if async_mode:
                        stream = await orig_fn_async(
                            self, *args,
                            model=model,
                            messages=current_messages,
                            **clean_kwargs
                        )
                    else:
                        stream = orig_fn_sync(
                            self, *args,
                            model=model,
                            messages=current_messages,
                            **clean_kwargs
                        )
                else:
                    if async_mode:
                        stream = await litellm.acompletion(
                            model=model,
                            messages=current_messages,
                            api_key=api_key,
                            **clean_kwargs
                        )
                    else:
                        stream = litellm.completion(
                            model=model,
                            messages=current_messages,
                            api_key=api_key,
                            **clean_kwargs
                        )

                # Process stream
                if async_mode:
                    async for chunk in stream:
                        delta = chunk.choices[0].delta.content or ""
                        buffer += delta
                        yield chunk
                        seq_num += 1

                        # Check for complete fences
                        while True:
                            fence = extract_complete_fence(buffer)
                            if not fence:
                                break

                            # Execute fence immediately
                            # Use async execution if MCP servers are present
                            fence_name = f"{fence.fence_type}:{fence.action}"
                            if clog: clog.tool_call("code_fence", fence_name, fence.content)
                            t0 = time.time()
                            if fence.action == 'execute':
                                # Always use async executor in async mode so
                                # tool execution doesn't park the event loop.
                                # The mcp_servers gate that previously chose
                                # sync was a footgun — long fences (ffmpeg,
                                # network calls, etc.) blocked all other
                                # asyncio work.
                                if fence.fence_type == 'bash':
                                    output, code = await executor.execute_bash_async(fence.content, cwd)
                                else:
                                    output, code = await executor.execute_python_async(fence.content, cwd, pythonpath=skills_dir)
                                status = "completed" if code == 0 else "failed"
                            else:
                                output = executor.create_file(fence.fence_type, fence.content, skills_dir)
                                status = "completed"
                            dur = int((time.time() - t0) * 1000)
                            if clog: clog.tool_result("code_fence", fence_name, output, duration_ms=dur)

                            seq_num += 1
                            yield _make_execution_event(
                                fence_type=fence.fence_type,
                                code=fence.content,
                                output=output,
                                sequence_number=seq_num,
                                status=status,
                            )

                            executed_fences.append((fence, output))
                            buffer = remove_fence_from_buffer(buffer, fence)
                else:
                    for chunk in stream:
                        delta = chunk.choices[0].delta.content or ""
                        buffer += delta
                        yield chunk
                        seq_num += 1

                        while True:
                            fence = extract_complete_fence(buffer)
                            if not fence:
                                break

                            # Use async execution if MCP servers are present
                            fence_name = f"{fence.fence_type}:{fence.action}"
                            if clog: clog.tool_call("code_fence", fence_name, fence.content)
                            t0 = time.time()
                            if fence.action == 'execute':
                                if fence.fence_type == 'bash':
                                    if mcp_servers:
                                        output, code = await executor.execute_bash_async(fence.content, cwd)
                                    else:
                                        output, code = executor.execute_bash(fence.content, cwd)
                                else:
                                    if mcp_servers:
                                        output, code = await executor.execute_python_async(fence.content, cwd, pythonpath=skills_dir)
                                    else:
                                        output, code = executor.execute_python(fence.content, cwd, pythonpath=skills_dir)
                                status = "completed" if code == 0 else "failed"
                            else:
                                output = executor.create_file(fence.fence_type, fence.content, skills_dir)
                                status = "completed"
                            dur = int((time.time() - t0) * 1000)
                            if clog: clog.tool_result("code_fence", fence_name, output, duration_ms=dur)

                            seq_num += 1
                            yield _make_execution_event(
                                fence_type=fence.fence_type,
                                code=fence.content,
                                output=output,
                                sequence_number=seq_num,
                                status=status,
                            )

                            executed_fences.append((fence, output))
                            buffer = remove_fence_from_buffer(buffer, fence)

                # If no fences were executed, we're done
                if not executed_fences:
                    if clog:
                        clog.message("assistant", buffer)
                        clog.end(loop_count)
                    return

                # Continue conversation with results (stripped of hallucinations)
                # Only append assistant message if non-empty to avoid Anthropic API errors
                stripped_buffer = strip_content_after_fences(buffer)
                if clog: clog.message("assistant", stripped_buffer)
                if stripped_buffer.strip():
                    current_messages.append({"role": "assistant", "content": stripped_buffer})
                results_text = _format_results(executed_fences)
                current_messages.append({"role": "user", "content": results_text})
                if clog: clog.message("user", results_text)
            if clog: clog.end(loop_count)
            # Exit stack closes here, properly cleaning up MCP servers

    # Always return async generator - caller handles sync/async bridging
    # via _sync_generator_wrapper for sync calls
    return stream_with_execution()


# =============================================================================
# Bash Tool Mode Handlers
# =============================================================================

async def _handle_bash_tool_call(
    self,
    args,
    model: str,
    messages: list,
    mcp_servers: list | None,
    cwd: Path,
    executor: Executor,
    kwargs: dict,
    async_mode: bool,
    orig_fn_sync,
    orig_fn_async,
    server_cache: dict,
    bridge_cache: dict | None = None,
    skills_dir_override: Path | None = None
):
    """Handle bash tool mode call using native tool_calls interface."""
    _, provider, api_key, _ = llm_utils.get_llm_provider(model)
    bridge_socket_path = getattr(executor, 'bridge_socket_path', None)

    skills_dir = skills_dir_override or (cwd / 'skills')
    server_lookup, bridge_address, tool_manifest = await setup_skills_directory(
        skills_dir, mcp_servers, server_cache,
        bridge_socket_path=bridge_socket_path,
        bridge_cache=bridge_cache, executor=executor
    )
    set_bridge_env(bridge_address)

    # Clean kwargs - remove PTC-specific params
    clean_kwargs = {k: v for k, v in kwargs.items()
                    if k not in ('mcp_servers', 'mcp_strict', 'ptc_enabled', 'cwd', 'bash_tool')}

    # Merge BASH_TOOL_SCHEMA with any user-provided tools
    user_tools = clean_kwargs.pop('tools', None) or []
    tools = [BASH_TOOL_SCHEMA] + [t for t in user_tools if t.get('function', {}).get('name') != 'bash']

    current_messages = _inject_bash_tool_guidance(messages, tool_manifest)

    clog = create_log("bash_tool", model)
    if clog:
        for msg in current_messages:
            clog.message(msg.get("role", ""), msg.get("content", ""))

    loop_count = 0
    response = None
    while loop_count < MAX_LOOPS:
        loop_count += 1

        if provider == 'openai':
            if async_mode:
                response = await orig_fn_async(
                    self, *args, model=model, messages=current_messages, tools=tools, **clean_kwargs
                )
            else:
                response = orig_fn_sync(
                    self, *args, model=model, messages=current_messages, tools=tools, **clean_kwargs
                )
        else:
            from agentd.llm_dispatch import smart_acompletion, smart_completion
            if async_mode:
                response = await smart_acompletion(
                    model=model, messages=current_messages, tools=tools, api_key=api_key, **clean_kwargs
                )
            else:
                response = smart_completion(
                    model=model, messages=current_messages, tools=tools, api_key=api_key, **clean_kwargs
                )

        choice = response.choices[0]
        tool_calls = getattr(choice.message, 'tool_calls', None) or []

        if not tool_calls:
            content = choice.message.content or ""
            if clog:
                clog.message("assistant", content)
                clog.end(loop_count)
            return response

        logger.info(f"[BashTool] {len(tool_calls)} tool call(s)")
        if clog: clog.message("assistant", f"[{len(tool_calls)} bash tool call(s)]")

        # Append assistant message with tool_calls
        assistant_msg = {
            "role": "assistant",
            "content": choice.message.content,
            "tool_calls": [
                {"id": tc.id, "type": "function",
                 "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                for tc in tool_calls
            ]
        }
        current_messages.append(assistant_msg)

        # Execute tool calls (concurrent in async, sequential in sync)
        async def _exec_one(tc):
            if tc.function.name != 'bash':
                return tc.id, f"Error: unknown tool '{tc.function.name}'"
            try:
                args_dict = json.loads(tc.function.arguments)
            except json.JSONDecodeError as e:
                return tc.id, f"Error: invalid arguments JSON: {e}"
            command = args_dict.get('command', '')
            if clog: clog.tool_call("bash_tool", "bash", command)
            t0 = time.time()
            output, exit_code = await executor.execute_bash_async(command, cwd)
            dur = int((time.time() - t0) * 1000)
            safe_output = _truncate_output(output)
            if clog: clog.tool_result("bash_tool", "bash", safe_output, duration_ms=dur)
            logger.info(f"[BashTool] bash exit_code={exit_code}")
            return tc.id, safe_output or "(no output)"

        if async_mode:
            results = await asyncio.gather(*[_exec_one(tc) for tc in tool_calls])
        else:
            results = []
            for tc in tool_calls:
                if tc.function.name != 'bash':
                    results.append((tc.id, f"Error: unknown tool '{tc.function.name}'"))
                    continue
                try:
                    args_dict = json.loads(tc.function.arguments)
                except json.JSONDecodeError as e:
                    results.append((tc.id, f"Error: invalid arguments JSON: {e}"))
                    continue
                command = args_dict.get('command', '')
                if clog: clog.tool_call("bash_tool", "bash", command)
                t0 = time.time()
                output, exit_code = executor.execute_bash(command, cwd)
                dur = int((time.time() - t0) * 1000)
                safe_output = _truncate_output(output)
                if clog: clog.tool_result("bash_tool", "bash", safe_output, duration_ms=dur)
                logger.info(f"[BashTool] bash exit_code={exit_code}")
                results.append((tc.id, safe_output or "(no output)"))

        tool_results = [
            {"role": "tool", "tool_call_id": call_id, "content": content}
            for call_id, content in results
        ]
        current_messages.extend(tool_results)
        if clog:
            for tr in tool_results:
                clog.message("tool", tr.get("content", ""))

    if clog: clog.end(loop_count)
    logger.warning(f"[BashTool] Reached max loops ({MAX_LOOPS})")
    return response


async def _handle_bash_tool_streaming(
    self,
    args,
    model: str,
    messages: list,
    mcp_servers: list | None,
    cwd: Path,
    executor: Executor,
    kwargs: dict,
    async_mode: bool,
    orig_fn_sync,
    orig_fn_async,
    server_cache: dict,
    bridge_cache: dict | None = None,
    skills_dir_override: Path | None = None
):
    """Handle streaming bash tool mode call."""
    _, provider, api_key, _ = llm_utils.get_llm_provider(model)
    bridge_socket_path = getattr(executor, 'bridge_socket_path', None)

    skills_dir = skills_dir_override or (cwd / 'skills')

    clean_kwargs = {k: v for k, v in kwargs.items()
                    if k not in ('mcp_servers', 'mcp_strict', 'ptc_enabled', 'cwd', 'bash_tool', 'stream')}
    clean_kwargs['stream'] = True

    user_tools = clean_kwargs.pop('tools', None) or []
    tools = [BASH_TOOL_SCHEMA] + [t for t in user_tools if t.get('function', {}).get('name') != 'bash']

    async def stream_with_execution():
        async with AsyncExitStack() as exit_stack:
            server_lookup, bridge_address, tool_manifest = await setup_skills_directory(
                skills_dir, mcp_servers, server_cache,
                bridge_socket_path=bridge_socket_path,
                bridge_cache=bridge_cache, exit_stack=exit_stack, executor=executor
            )
            set_bridge_env(bridge_address)

            current_messages = _inject_bash_tool_guidance(messages, tool_manifest)

            clog = create_log("bash_tool_stream", model)
            if clog:
                for msg in current_messages:
                    clog.message(msg.get("role", ""), msg.get("content", ""))

            loop_count = 0
            while loop_count < MAX_LOOPS:
                loop_count += 1

                if provider == 'openai':
                    if async_mode:
                        stream = await orig_fn_async(
                            self, *args, model=model, messages=current_messages, tools=tools, **clean_kwargs
                        )
                    else:
                        stream = orig_fn_sync(
                            self, *args, model=model, messages=current_messages, tools=tools, **clean_kwargs
                        )
                else:
                    if async_mode:
                        stream = await litellm.acompletion(
                            model=model, messages=current_messages, tools=tools, api_key=api_key, **clean_kwargs
                        )
                    else:
                        stream = litellm.completion(
                            model=model, messages=current_messages, tools=tools, api_key=api_key, **clean_kwargs
                        )

                # Accumulate tool calls from stream
                accumulated_content = ""
                accumulated_tool_calls: dict[int, dict] = {}

                async def _process_stream(s):
                    nonlocal accumulated_content
                    async for chunk in s:
                        yield chunk
                        choice = chunk.choices[0] if chunk.choices else None
                        if not choice:
                            continue
                        delta = choice.delta
                        if delta.content:
                            accumulated_content += delta.content
                        if getattr(delta, 'tool_calls', None):
                            for tc_delta in delta.tool_calls:
                                idx = tc_delta.index
                                if idx not in accumulated_tool_calls:
                                    accumulated_tool_calls[idx] = {
                                        "id": "", "type": "function",
                                        "function": {"name": "", "arguments": ""}
                                    }
                                if tc_delta.id:
                                    accumulated_tool_calls[idx]["id"] = tc_delta.id
                                if tc_delta.function:
                                    if tc_delta.function.name:
                                        accumulated_tool_calls[idx]["function"]["name"] += tc_delta.function.name
                                    if tc_delta.function.arguments:
                                        accumulated_tool_calls[idx]["function"]["arguments"] += tc_delta.function.arguments

                if async_mode:
                    async for chunk in _process_stream(stream):
                        yield chunk
                else:
                    async for chunk in _process_stream(stream):
                        yield chunk

                if not accumulated_tool_calls:
                    if clog:
                        clog.message("assistant", accumulated_content)
                        clog.end(loop_count)
                    return

                tool_calls_list = [accumulated_tool_calls[i] for i in sorted(accumulated_tool_calls)]
                logger.info(f"[BashTool stream] {len(tool_calls_list)} tool call(s)")

                # Append assistant message
                current_messages.append({
                    "role": "assistant",
                    "content": accumulated_content or None,
                    "tool_calls": tool_calls_list
                })

                # Execute tool calls
                tool_results = []
                seq_num = 0
                for tc in tool_calls_list:
                    fn_name = tc["function"]["name"]
                    if fn_name != "bash":
                        tool_results.append({
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": f"Error: unknown tool '{fn_name}'"
                        })
                        continue
                    try:
                        args_dict = json.loads(tc["function"]["arguments"])
                    except json.JSONDecodeError as e:
                        tool_results.append({
                            "role": "tool", "tool_call_id": tc["id"],
                            "content": f"Error: invalid arguments: {e}"
                        })
                        continue
                    command = args_dict.get("command", "")
                    if clog: clog.tool_call("bash_tool", "bash", command)
                    t0 = time.time()
                    output, exit_code = await executor.execute_bash_async(command, cwd)
                    dur = int((time.time() - t0) * 1000)
                    safe_output = _truncate_output(output)
                    if clog: clog.tool_result("bash_tool", "bash", safe_output, duration_ms=dur)
                    logger.info(f"[BashTool stream] bash exit_code={exit_code}")

                    # Surface execution as a display event so consumers can
                    # render tool cards the same way as PTC fence mode.
                    seq_num += 1
                    yield _make_execution_event(
                        fence_type="bash",
                        code=command,
                        output=safe_output,
                        sequence_number=seq_num,
                        status="completed" if exit_code == 0 else "failed",
                    )

                    tool_results.append({
                        "role": "tool", "tool_call_id": tc["id"],
                        "content": safe_output or "(no output)"
                    })

                current_messages.extend(tool_results)
                if clog:
                    for tr in tool_results:
                        clog.message("tool", tr.get("content", ""))

            if clog: clog.end(loop_count)

    return stream_with_execution()


# =============================================================================
# Responses API Handlers
# =============================================================================

def _extract_responses_content(response, provider: str) -> str:
    """Extract text content from Responses API response."""
    if provider == 'openai':
        # Responses API returns output array
        for item in getattr(response, 'output', []):
            if getattr(item, 'type', None) == 'message':
                for content in getattr(item, 'content', []):
                    if getattr(content, 'type', None) == 'output_text':
                        return getattr(content, 'text', '')
        return ""
    else:
        # LiteLLM format
        output = response.get('output', [])
        for item in output:
            if item.get('type') == 'message':
                for content in item.get('content', []):
                    if content.get('type') == 'output_text':
                        return content.get('text', '')
        return ""


def _format_results_for_responses(results: list[tuple[CodeFence, str]]) -> list[dict]:
    """Format execution results for Responses API input format."""
    formatted = []
    for fence, output in results:
        if fence.action == 'execute':
            safe_output = _truncate_output(output)
            text = f"```\n$ {fence.content if fence.fence_type == 'bash' else f'python {fence.fence_type}'}\n{safe_output}\n```"
        else:
            text = f"Created file: {fence.fence_type}"
        formatted.append(text)
    return [{"role": "user", "content": "Execution results:\n" + "\n\n".join(formatted)}]


# PTC uses the same response store as the harnesses (agentd.harness.responses):
# ``previous_response_id`` replays the stored conversation as input (from any
# harness), and each PTC response is recorded under its id, so the next call,
# on PTC or another harness, can continue it. Ids the store doesn't know
# (e.g. responses stored by the provider) are passed through unchanged.

def _ptc_conversation(client_obj, input_data, kwargs: dict):
    """(input, kwargs, conversation to record or None) for a PTC Responses call."""
    from agentd.harness import responses as hr

    chars = kwargs.get("history_chars")
    kwargs = {k: v for k, v in kwargs.items() if k != "history_chars"}
    previous = kwargs.get("previous_response_id")
    if previous and hr._load(client_obj, previous) is None:
        return input_data, kwargs, None  # not ours: the provider's own state
    try:
        messages, _ = hr._conversation(client_obj, "ptc", input_data, kwargs.get("instructions"), previous)
    except ValueError:
        if previous:
            raise
        return input_data, kwargs, None  # non-message input items: pass through, unrecorded
    rest = {k: v for k, v in kwargs.items() if k not in ("previous_response_id", "instructions")}
    return _recent_input(messages, chars), rest, messages


def _recent_input(messages: list[dict], chars: int | None) -> list[dict]:
    """``messages`` as a model's input: all of them when the ones before the last fit in
    ``chars`` characters (agentd.harness.chat.HISTORY_CHARS); otherwise the system ones,
    the end of the rest from a user message on, saying how many aren't shown, and the last."""
    from agentd.harness.chat import recent

    system = [dict(m) for m in messages if m["role"] in ("system", "developer")]
    history = [(m["role"], m["content"]) for m in messages[:-1] if m["role"] not in ("system", "developer")]
    kept, left_out = recent(history, chars)
    if not left_out:
        return [dict(m) for m in messages]
    while kept and kept[0][0] != "user":
        kept, left_out = kept[1:], left_out + 1
    rest = [{"role": role, "content": content} for role, content in kept] + [dict(messages[-1])]
    rest[0]["content"] = f"[{left_out} earlier messages of this conversation aren't shown]\n\n{rest[0]['content']}"
    return system + rest


def _response_id(response) -> str | None:
    rid = getattr(response, "id", None)
    if rid is None and hasattr(response, "get"):
        rid = response.get("id")
    return rid


def _record_ptc(client_obj, response_ids, conversation: list[dict], reply: str) -> None:
    from agentd.harness import responses as hr

    for rid in dict.fromkeys(r for r in response_ids if r):
        hr._remember(client_obj, rid, "ptc", None, conversation, reply)


def _restore_fields(response, kwargs: dict) -> None:
    """The returned response shows the caller's instructions / previous_response_id
    (agentd sent them to the model as input instead)."""
    for field in ("instructions", "previous_response_id"):
        if kwargs.get(field) is not None:
            try:
                setattr(response, field, kwargs[field])
            except Exception:
                pass


async def _handle_ptc_responses_call(
    self,
    args,
    model: str,
    input_data: list | str,
    mcp_servers: list | None,
    cwd: Path,
    executor: Executor,
    kwargs: dict,
    async_mode: bool,
    orig_fn_sync,
    orig_fn_async,
    server_cache: dict,
    bridge_cache: dict | None = None,
    skills_dir_override: Path | None = None
):
    """Handle PTC call for Responses API."""
    # Detect provider
    _, provider, api_key, _ = llm_utils.get_llm_provider(model)
    client_obj = getattr(self, "_client", None)
    caller_kwargs = kwargs
    input_data, kwargs, conversation = _ptc_conversation(client_obj, input_data, kwargs)

    # Check if executor needs Unix socket for MCP bridge
    bridge_socket_path = getattr(executor, 'bridge_socket_path', None)

    # Setup skills directory
    skills_dir = skills_dir_override or (cwd / 'skills')
    server_lookup, bridge_address, tool_manifest = await setup_skills_directory(
        skills_dir, mcp_servers, server_cache,
        bridge_socket_path=bridge_socket_path,
        bridge_cache=bridge_cache, executor=executor
    )

    # Set environment variables for executor
    set_bridge_env(bridge_address)

    # Clean kwargs
    clean_kwargs = {k: v for k, v in kwargs.items()
                    if k not in ('mcp_servers', 'mcp_strict', 'ptc_enabled', 'cwd')}

    # Inject PTC guidance with tool manifest
    current_input = _inject_ptc_guidance_responses(input_data, tool_manifest)
    start = len(current_input)

    def finish(response, content):
        if conversation is not None:
            _record_ptc(client_obj, [_response_id(response)], conversation + current_input[start:], content)
            _restore_fields(response, caller_kwargs)
        return response

    clog = create_log("ptc_responses", model)
    if clog:
        for msg in current_input:
            clog.message(msg.get("role", ""), msg.get("content", ""))

    loop_count = 0
    while loop_count < MAX_LOOPS:
        loop_count += 1

        # Call LLM
        if provider == 'openai':
            if async_mode:
                response = await orig_fn_async(
                    self, *args,
                    model=model,
                    input=current_input,
                    **clean_kwargs
                )
            else:
                response = orig_fn_sync(
                    self, *args,
                    model=model,
                    input=current_input,
                    **clean_kwargs
                )
        else:
            if async_mode:
                response = await litellm.aresponses(
                    model=model,
                    input=current_input,
                    api_key=api_key,
                    **clean_kwargs
                )
            else:
                response = litellm.responses(
                    model=model,
                    input=current_input,
                    api_key=api_key,
                    **clean_kwargs
                )

        content = _extract_responses_content(response, provider)
        if clog: clog.message("assistant", content)
        fences = parse_code_fences(content)

        if not fences:
            if clog: clog.end(loop_count)
            return finish(response, content)

        logger.info(f"[Responses] Found {len(fences)} code fences to execute")

        # Execute fences
        # Use async execution if MCP servers are present (keeps loop running for callbacks)
        results = []
        for fence in fences:
            fence_name = f"{fence.fence_type}:{fence.action}"
            if fence.action == 'execute':
                if clog: clog.tool_call("code_fence", fence_name, fence.content)
                t0 = time.time()
                if fence.fence_type == 'bash':
                    if mcp_servers:
                        output, code = await executor.execute_bash_async(fence.content, cwd)
                    else:
                        output, code = executor.execute_bash(fence.content, cwd)
                else:
                    if mcp_servers:
                        output, code = await executor.execute_python_async(fence.content, cwd, pythonpath=skills_dir)
                    else:
                        output, code = executor.execute_python(fence.content, cwd, pythonpath=skills_dir)
                dur = int((time.time() - t0) * 1000)
                if clog: clog.tool_result("code_fence", fence_name, output, duration_ms=dur)
                results.append((fence, output))
            elif fence.action == 'create':
                if clog: clog.tool_call("code_fence", fence_name, fence.content)
                t0 = time.time()
                msg = executor.create_file(fence.fence_type, fence.content, skills_dir)
                dur = int((time.time() - t0) * 1000)
                if clog: clog.tool_result("code_fence", fence_name, msg, duration_ms=dur)
                results.append((fence, msg))

        # Append to input for next iteration (stripped of hallucinations)
        # Only append assistant message if content is non-empty to avoid Anthropic API errors
        stripped_content = strip_content_after_fences(content)
        if stripped_content.strip():
            current_input.append({"role": "assistant", "content": stripped_content})
        results_items = _format_results_for_responses(results)
        current_input.extend(results_items)
        if clog:
            for item in results_items:
                clog.message(item.get("role", ""), item.get("content", ""))

    if clog: clog.end(loop_count)
    logger.warning(f"[Responses] Reached max loops ({MAX_LOOPS})")
    return finish(response, content)


_FOLD = object()  # (from the loop) the questions waiting were taken in: the rest answers the latest
_END = object()


def _as_messages(input_data) -> list[dict]:
    """A Responses call's own input, as messages to add to a running conversation."""
    if isinstance(input_data, str):
        return [{"role": "user", "content": input_data}]
    return [dict(m) if isinstance(m, dict) else m for m in input_data or []]


class _PtcRun:
    """A conversation's streaming PTC loop, in a task of its own, so that it behaves like
    the live harnesses' sessions (agentd.harness.live): a question sent (with the same
    ``previous_response_id``) while it runs is taken in before its next model call, and
    the rest of the run answers it; a caller that stops reading doesn't stop it;
    :meth:`interrupt` does (a fence running then is killed in the sandbox)."""

    def __init__(self):
        self.inbox: list[dict] = []
        self.task: asyncio.Task | None = None
        self.ending = False                       # the loop has given its last answer
        self._out: asyncio.Queue | None = None    # the caller the events go to now
        self._waiting: list[asyncio.Queue] = []   # callers whose questions wait in the inbox

    @property
    def joinable(self) -> bool:
        return self.task is not None and not self.task.done() and not self.ending

    def start(self, events, forget) -> AsyncIterator:
        self._out = asyncio.Queue()
        reader = self._read(self._out)

        async def pump():
            try:
                async for event in events:
                    if event is _FOLD:
                        *done, latest = [self._out, *self._waiting]
                        for q in done:
                            q.put_nowait(_END)
                        self._out, self._waiting = latest, []
                    else:
                        self._out.put_nowait(event)
            except asyncio.CancelledError:
                pass  # interrupted
            except Exception as e:  # noqa: BLE001
                self._out.put_nowait(e)
            finally:
                forget()
                for q in [self._out, *self._waiting]:
                    q.put_nowait(_END)
        self.task = asyncio.ensure_future(pump())
        return reader

    def join(self, input_data) -> AsyncIterator:
        q: asyncio.Queue = asyncio.Queue()
        self.inbox.extend(_as_messages(input_data))
        self._waiting.append(q)
        return self._read(q)

    def take(self) -> list[dict]:
        messages, self.inbox = self.inbox, []
        return messages

    def interrupt(self) -> bool:
        if self.task is None or self.task.done():
            return False
        self.task.cancel()
        return True

    @staticmethod
    async def _read(q: asyncio.Queue):
        while True:
            event = await q.get()
            if event is _END:
                return
            if isinstance(event, BaseException):
                raise event
            yield event


async def _handle_ptc_responses_streaming(
    self,
    args,
    model: str,
    input_data: list | str,
    mcp_servers: list | None,
    cwd: Path,
    executor: Executor,
    kwargs: dict,
    async_mode: bool,
    orig_fn_sync,
    orig_fn_async,
    server_cache: dict,
    bridge_cache: dict | None = None,
    skills_dir_override: Path | None = None
):
    """Handle streaming PTC call for Responses API. (Async: a call continuing a conversation
    whose loop is still running joins it: _PtcRun.)"""
    # Detect provider
    _, provider, api_key, _ = llm_utils.get_llm_provider(model)
    client_obj = getattr(self, "_client", None)
    runs = client_obj.__dict__.setdefault("_ptc_runs", {}) if async_mode and client_obj is not None else None
    key = kwargs.get("previous_response_id")
    if runs is not None and key and (running := runs.get(key)) is not None and running.joinable:
        return running.join(input_data)
    run = _PtcRun() if runs is not None else None
    input_data, kwargs, conversation = _ptc_conversation(client_obj, input_data, kwargs)

    # Check if executor needs Unix socket for MCP bridge
    bridge_socket_path = getattr(executor, 'bridge_socket_path', None)

    skills_dir = skills_dir_override or (cwd / 'skills')

    # Clean kwargs
    clean_kwargs = {k: v for k, v in kwargs.items()
                    if k not in ('mcp_servers', 'mcp_strict', 'ptc_enabled', 'cwd', 'stream')}
    clean_kwargs['stream'] = True

    current_input = None

    async def stream_with_execution():
        """Generator that manages MCP lifecycle via AsyncExitStack."""
        async with AsyncExitStack() as exit_stack:
            # Setup skills directory with exit stack for proper MCP cleanup
            server_lookup, bridge_address, tool_manifest = await setup_skills_directory(
                skills_dir, mcp_servers, server_cache,
                bridge_socket_path=bridge_socket_path,
                bridge_cache=bridge_cache, exit_stack=exit_stack, executor=executor
            )

            # Set environment variables for executor
            set_bridge_env(bridge_address)

            nonlocal current_input
            # Inject PTC guidance with tool manifest (after setup so manifest is available)
            current_input = _inject_ptc_guidance_responses(input_data, tool_manifest)
            start = len(current_input)
            response_ids = []  # every model round's response; the turn is recorded under each

            def note(event):
                if getattr(event, "type", None) == "response.completed":
                    response_ids.append(_response_id(getattr(event, "response", None)))

            clog = create_log("ptc_responses_stream", model)
            if clog:
                for msg in current_input:
                    clog.message(msg.get("role", ""), msg.get("content", ""))

            loop_count = 0
            seq_num = 0  # Track sequence numbers for events
            while loop_count < MAX_LOOPS:
                loop_count += 1
                buffer = ""
                executed_fences = []
                if run is not None and run.inbox:  # questions sent meanwhile: the rest answers them
                    current_input.extend(run.take())
                    yield _FOLD

                # Get stream
                if provider == 'openai':
                    if async_mode:
                        stream = await orig_fn_async(
                            self, *args,
                            model=model,
                            input=current_input,
                            **clean_kwargs
                        )
                    else:
                        stream = orig_fn_sync(
                            self, *args,
                            model=model,
                            input=current_input,
                            **clean_kwargs
                        )
                else:
                    if async_mode:
                        stream = await litellm.aresponses(
                            model=model,
                            input=current_input,
                            api_key=api_key,
                            **clean_kwargs
                        )
                    else:
                        stream = litellm.responses(
                            model=model,
                            input=current_input,
                            api_key=api_key,
                            **clean_kwargs
                        )

                # Process stream - extract text from response events
                if async_mode:
                    async for event in stream:
                        note(event)
                        yield event
                        seq_num += 1

                        # Extract text from streaming events
                        event_type = getattr(event, 'type', None)
                        if event_type == 'response.output_text.delta':
                            delta = getattr(event, 'delta', '')
                            buffer += delta

                            # Check for complete fences
                            while True:
                                fence = extract_complete_fence(buffer)
                                if not fence:
                                    break

                                # Execute fence
                                # Use async execution if MCP servers are present (keeps loop running for callbacks)
                                fence_name = f"{fence.fence_type}:{fence.action}"
                                if clog: clog.tool_call("code_fence", fence_name, fence.content)
                                t0 = time.time()
                                if fence.action == 'execute':
                                    # Async: never blocks the loop, and an interrupt kills the fence.
                                    if fence.fence_type == 'bash':
                                        output, code = await executor.execute_bash_async(fence.content, cwd)
                                    else:
                                        output, code = await executor.execute_python_async(fence.content, cwd, pythonpath=skills_dir)
                                    status = "completed" if code == 0 else "failed"
                                else:
                                    output = executor.create_file(fence.fence_type, fence.content, skills_dir)
                                    status = "completed"
                                dur = int((time.time() - t0) * 1000)
                                if clog: clog.tool_result("code_fence", fence_name, output, duration_ms=dur)

                                # Emit OpenAI-compatible code interpreter event
                                seq_num += 1
                                yield _make_execution_event(
                                    fence_type=fence.fence_type,
                                    code=fence.content,
                                    output=output,
                                    sequence_number=seq_num,
                                    status=status
                                )

                                executed_fences.append((fence, output))
                                buffer = remove_fence_from_buffer(buffer, fence)
                else:
                    for event in stream:
                        note(event)
                        yield event
                        seq_num += 1

                        event_type = getattr(event, 'type', None)
                        if event_type == 'response.output_text.delta':
                            delta = getattr(event, 'delta', '')
                            buffer += delta

                            while True:
                                fence = extract_complete_fence(buffer)
                                if not fence:
                                    break

                                fence_name = f"{fence.fence_type}:{fence.action}"
                                if clog: clog.tool_call("code_fence", fence_name, fence.content)
                                t0 = time.time()
                                if fence.action == 'execute':
                                    if fence.fence_type == 'bash':
                                        if mcp_servers:
                                            output, code = await executor.execute_bash_async(fence.content, cwd)
                                        else:
                                            output, code = executor.execute_bash(fence.content, cwd)
                                    else:
                                        if mcp_servers:
                                            output, code = await executor.execute_python_async(fence.content, cwd, pythonpath=skills_dir)
                                        else:
                                            output, code = executor.execute_python(fence.content, cwd, pythonpath=skills_dir)
                                    status = "completed" if code == 0 else "failed"
                                else:
                                    output = executor.create_file(fence.fence_type, fence.content, skills_dir)
                                    status = "completed"
                                dur = int((time.time() - t0) * 1000)
                                if clog: clog.tool_result("code_fence", fence_name, output, duration_ms=dur)

                                # Emit OpenAI-compatible code interpreter event
                                seq_num += 1
                                yield _make_execution_event(
                                    fence_type=fence.fence_type,
                                    code=fence.content,
                                    output=output,
                                    sequence_number=seq_num,
                                    status=status
                                )

                                executed_fences.append((fence, output))
                                buffer = remove_fence_from_buffer(buffer, fence)

                # If no fences executed, we're done (unless a question came meanwhile)
                if not executed_fences:
                    if run is not None and run.inbox:
                        if buffer.strip():
                            current_input.append({"role": "assistant", "content": buffer})
                        continue
                    if run is not None:
                        run.ending = True
                    if clog:
                        clog.message("assistant", buffer)
                        clog.end(loop_count)
                    if conversation is not None:
                        _record_ptc(client_obj, response_ids, conversation + current_input[start:], buffer)
                    return

                # Continue with results (stripped of hallucinations)
                # Only append assistant message if buffer is non-empty to avoid Anthropic API errors
                stripped_buffer = strip_content_after_fences(buffer)
                if clog: clog.message("assistant", stripped_buffer)
                if stripped_buffer.strip():
                    current_input.append({"role": "assistant", "content": stripped_buffer})
                results_items = _format_results_for_responses(executed_fences)
                current_input.extend(results_items)
                if clog:
                    for item in results_items:
                        clog.message(item.get("role", ""), item.get("content", ""))
            if clog: clog.end(loop_count)
            # Exit stack closes here, properly cleaning up MCP servers

    if run is not None:
        if key:
            runs[key] = run
        return run.start(stream_with_execution(),
                         forget=lambda: runs.pop(key, None) if key and runs.get(key) is run else None)
    return stream_with_execution()


# =============================================================================
# Client Patching
# =============================================================================

def patch_openai_with_ptc(
    client,
    cwd: str | Path = ".",
    executor: Executor | None = None,
    skills_dir: str | Path | None = None,
    bash_tool: bool = False,
    harness: str = "ptc",
    harness_options: dict[str, dict] | None = None,
    on_unprompted=None,
    on_background=None,
):
    """
    Patch OpenAI client to use programmatic tool calling.

    Unlike patch_openai_with_mcp, this does NOT pass tools to the LLM.
    Instead, it parses code fences from responses and executes them.

    Supports any model via LiteLLM:
    - OpenAI: "gpt-4o", "gpt-4o-mini"
    - Anthropic: "claude-sonnet-4-20250514"
    - Google: "gemini/gemini-2.0-flash"

    Args:
        client: OpenAI or AsyncOpenAI client
        cwd: Working directory for skill scripts (default: current directory)
        executor: Sandbox to run code and harnesses in (default: KrunExecutor
            if libkrun is set up, else DockerExecutor; see agentd.sandbox)
        skills_dir: Custom skills directory (default: cwd/skills)
        harness: Agent loop: "ptc" (agentd's own), or "claude-code" / "codex" / "opencode" / "omp"
            (running inside the sandbox executor), for both chat.completions
            and responses. Overridable per call with ``harness=``; switching
            keeps the conversation (see agentd.harness.chat / .responses).
        harness_options: Per-harness settings, e.g. for Codex on a custom
            OpenAI-compatible server with some features off::

                {"codex": {"upstream": ModelUpstream("http://10.0.2.58:8080/v1", api="chat"),
                           "model": "qwen3-coder",
                           "config": {"web_search": "disabled",
                                      "features": {"multi_agent": False}}}}

            (keys are the harness's fields; see agentd.harness.codex).
        on_unprompted: Called with each turn a harness starts on its own (Claude
            Code, when a background task finishes), as a Responses event
            stream like ``responses.create(stream=True)``'s; its completed
            response continues the conversation (``agentd.unprompted`` is
            true). It may return a coroutine (scheduled). Without it, they
            queue on the harness (``.unprompted``).
        on_background: Called with a session's id and its background jobs
            (as ``agentd.background``) when one starts or ends (Claude Code).

    Returns:
        Patched client
    """
    is_async = client.__class__.__name__ == 'AsyncOpenAI'
    if executor is None:
        from agentd.sandbox.executor import default_executor
        executor = default_executor()
    cwd_path = Path(cwd).resolve()
    skills_path = Path(skills_dir).resolve() if skills_dir else None

    # Add per-client caches and config
    client._mcp_server_cache = {}
    client._bridge_cache = {}
    client._skills_dir = skills_path  # Custom skills dir (or None for default)
    client._bash_tool = bash_tool
    client._harness = harness
    client._harness_options = dict(harness_options or {})
    client._on_unprompted = on_unprompted
    client._on_background = on_background
    client._agentd_executor = executor  # for agentd.available(client)
    client._agentd_cwd = cwd_path  # where its harness sessions are filed (agentd.fork_conversation)
    for name in client._harness_options:
        if name not in ("claude-code", "codex", "opencode", "omp"):
            raise ValueError(f"harness_options: unknown harness {name!r}")

    # Store original methods
    orig_completions_sync = Completions.create
    orig_completions_async = AsyncCompletions.create

    @wraps(orig_completions_sync)
    def patched_completions_sync(self, *args, model=None, messages=None,
                                  mcp_servers=None, mcp_strict=False,
                                  ptc_enabled=True, bash_tool=False, stream=False, harness=None, **kwargs):
        if not ptc_enabled:
            return orig_completions_sync(self, *args, model=model, messages=messages, stream=stream, **kwargs)

        client_obj = getattr(self, '_client', None) or getattr(self, 'client', None)
        server_cache = getattr(client_obj, '_mcp_server_cache', {}) if client_obj else {}
        bridge_cache = getattr(client_obj, '_bridge_cache', {}) if client_obj else {}
        skills_override = getattr(client_obj, '_skills_dir', None) if client_obj else None
        use_bash_tool = bash_tool or getattr(client_obj, '_bash_tool', False)

        harness_name = harness or getattr(client_obj, '_harness', 'ptc')
        if harness_name != 'ptc':
            from agentd.harness import chat as harness_chat
            call = dict(client_obj=client, harness_name=harness_name, model=model, messages=messages,
                        mcp_servers=mcp_servers, cwd=cwd_path, executor=executor, server_cache=server_cache,
                        bridge_cache=bridge_cache, skills_override=skills_override,
                        session_id=kwargs.get('session_id'))
            if stream:
                return _sync_generator_wrapper(harness_chat.stream_completion(**call))
            return _run_async(harness_chat.handle_completion(**call))

        if use_bash_tool:
            if stream:
                async_gen = _handle_bash_tool_streaming(
                    self, args, model, messages, mcp_servers, cwd_path, executor,
                    kwargs, False, orig_completions_sync, orig_completions_async, server_cache, bridge_cache, skills_override
                )
                return _sync_generator_wrapper(async_gen)
            else:
                return _run_async(_handle_bash_tool_call(
                    self, args, model, messages, mcp_servers, cwd_path, executor,
                    kwargs, False, orig_completions_sync, orig_completions_async, server_cache, bridge_cache, skills_override
                ))

        if stream:
            # For sync streaming, wrap async generator directly (don't use _run_async)
            async_gen = _handle_ptc_streaming(
                self, args, model, messages, mcp_servers, cwd_path, executor,
                kwargs, False, orig_completions_sync, orig_completions_async, server_cache, bridge_cache, skills_override
            )
            return _sync_generator_wrapper(async_gen)
        else:
            return _run_async(_handle_ptc_call(
                self, args, model, messages, mcp_servers, cwd_path, executor,
                kwargs, False, orig_completions_sync, orig_completions_async, server_cache, bridge_cache, skills_override
            ))

    @wraps(orig_completions_async)
    async def patched_completions_async(self, *args, model=None, messages=None,
                                         mcp_servers=None, mcp_strict=False,
                                         ptc_enabled=True, bash_tool=False, stream=False, harness=None, **kwargs):
        if not ptc_enabled:
            return await orig_completions_async(self, *args, model=model, messages=messages, stream=stream, **kwargs)

        client_obj = getattr(self, '_client', None) or getattr(self, 'client', None)
        server_cache = getattr(client_obj, '_mcp_server_cache', {}) if client_obj else {}
        bridge_cache = getattr(client_obj, '_bridge_cache', {}) if client_obj else {}
        skills_override = getattr(client_obj, '_skills_dir', None) if client_obj else None
        use_bash_tool = bash_tool or getattr(client_obj, '_bash_tool', False)

        harness_name = harness or getattr(client_obj, '_harness', 'ptc')
        if harness_name != 'ptc':
            from agentd.harness import chat as harness_chat
            call = dict(client_obj=client, harness_name=harness_name, model=model, messages=messages,
                        mcp_servers=mcp_servers, cwd=cwd_path, executor=executor, server_cache=server_cache,
                        bridge_cache=bridge_cache, skills_override=skills_override,
                        session_id=kwargs.get('session_id'))
            if stream:
                return harness_chat.stream_completion(**call)
            return await harness_chat.handle_completion(**call)

        if use_bash_tool:
            if stream:
                return await _handle_bash_tool_streaming(
                    self, args, model, messages, mcp_servers, cwd_path, executor,
                    kwargs, True, orig_completions_sync, orig_completions_async, server_cache, bridge_cache, skills_override
                )
            else:
                return await _handle_bash_tool_call(
                    self, args, model, messages, mcp_servers, cwd_path, executor,
                    kwargs, True, orig_completions_sync, orig_completions_async, server_cache, bridge_cache, skills_override
                )

        if stream:
            return await _handle_ptc_streaming(
                self, args, model, messages, mcp_servers, cwd_path, executor,
                kwargs, True, orig_completions_sync, orig_completions_async, server_cache, bridge_cache, skills_override
            )
        else:
            return await _handle_ptc_call(
                self, args, model, messages, mcp_servers, cwd_path, executor,
                kwargs, True, orig_completions_sync, orig_completions_async, server_cache, bridge_cache, skills_override
            )

    # Store original Responses methods
    orig_responses_sync = Responses.create
    orig_responses_async = AsyncResponses.create

    @wraps(orig_responses_sync)
    def patched_responses_sync(self, *args, model=None, input=None,
                                mcp_servers=None, mcp_strict=False,
                                ptc_enabled=True, stream=False, harness=None, **kwargs):
        if not ptc_enabled:
            return orig_responses_sync(self, *args, model=model, input=input, stream=stream, **kwargs)

        client_obj = getattr(self, '_client', None) or getattr(self, 'client', None)
        server_cache = getattr(client_obj, '_mcp_server_cache', {}) if client_obj else {}
        bridge_cache = getattr(client_obj, '_bridge_cache', {}) if client_obj else {}
        skills_override = getattr(client_obj, '_skills_dir', None) if client_obj else None

        harness_name = harness or getattr(client_obj, '_harness', 'ptc')
        if harness_name != 'ptc':
            from agentd.harness import responses as harness_responses
            call = dict(client_obj=client, harness_name=harness_name, model=model, input_data=input,
                        kwargs=kwargs, mcp_servers=mcp_servers, cwd=cwd_path, executor=executor,
                        server_cache=server_cache, bridge_cache=bridge_cache, skills_override=skills_override)
            if stream:
                return _sync_generator_wrapper(harness_responses.stream_response(**call))
            return _run_async(harness_responses.handle_response(**call))

        if stream:
            # For sync streaming, wrap async generator directly (don't use _run_async)
            async_gen = _handle_ptc_responses_streaming(
                self, args, model, input, mcp_servers, cwd_path, executor,
                kwargs, False, orig_responses_sync, orig_responses_async, server_cache, bridge_cache, skills_override
            )
            return _sync_generator_wrapper(async_gen)
        else:
            return _run_async(_handle_ptc_responses_call(
                self, args, model, input, mcp_servers, cwd_path, executor,
                kwargs, False, orig_responses_sync, orig_responses_async, server_cache, bridge_cache, skills_override
            ))

    @wraps(orig_responses_async)
    async def patched_responses_async(self, *args, model=None, input=None,
                                       mcp_servers=None, mcp_strict=False,
                                       ptc_enabled=True, stream=False, harness=None, **kwargs):
        if not ptc_enabled:
            return await orig_responses_async(self, *args, model=model, input=input, stream=stream, **kwargs)

        client_obj = getattr(self, '_client', None) or getattr(self, 'client', None)
        server_cache = getattr(client_obj, '_mcp_server_cache', {}) if client_obj else {}
        bridge_cache = getattr(client_obj, '_bridge_cache', {}) if client_obj else {}
        skills_override = getattr(client_obj, '_skills_dir', None) if client_obj else None

        harness_name = harness or getattr(client_obj, '_harness', 'ptc')
        if harness_name != 'ptc':
            from agentd.harness import responses as harness_responses
            call = dict(client_obj=client, harness_name=harness_name, model=model, input_data=input,
                        kwargs=kwargs, mcp_servers=mcp_servers, cwd=cwd_path, executor=executor,
                        server_cache=server_cache, bridge_cache=bridge_cache, skills_override=skills_override)
            if stream:
                return harness_responses.stream_response(**call)
            return await harness_responses.handle_response(**call)

        if stream:
            return await _handle_ptc_responses_streaming(
                self, args, model, input, mcp_servers, cwd_path, executor,
                kwargs, True, orig_responses_sync, orig_responses_async, server_cache, bridge_cache, skills_override
            )
        else:
            return await _handle_ptc_responses_call(
                self, args, model, input, mcp_servers, cwd_path, executor,
                kwargs, True, orig_responses_sync, orig_responses_async, server_cache, bridge_cache, skills_override
            )

    # Store original Embeddings methods
    orig_embeddings_sync = Embeddings.create
    orig_embeddings_async = AsyncEmbeddings.create

    @wraps(orig_embeddings_sync)
    def patched_embeddings_sync(self, *args, model=None, input=None, **kwargs):
        if isinstance(input, str):
            input = [input]
        _, provider, api_key, _ = llm_utils.get_llm_provider(model)
        if provider == 'openai':
            return orig_embeddings_sync(self, *args, model=model, input=input, **kwargs)
        return litellm.embedding(model=model, input=input, api_key=api_key, **kwargs)

    @wraps(orig_embeddings_async)
    async def patched_embeddings_async(self, *args, model=None, input=None, **kwargs):
        if isinstance(input, str):
            input = [input]
        _, provider, api_key, _ = llm_utils.get_llm_provider(model)
        if provider == 'openai':
            return await orig_embeddings_async(self, *args, model=model, input=input, **kwargs)
        return await litellm.aembedding(model=model, input=input, api_key=api_key, **kwargs)

    # Apply patches
    if is_async:
        client.chat.completions.create = types.MethodType(patched_completions_async, client.chat.completions)
        client.responses.create = types.MethodType(patched_responses_async, client.responses)
        client.embeddings.create = types.MethodType(patched_embeddings_async, client.embeddings)
    else:
        client.chat.completions.create = types.MethodType(patched_completions_sync, client.chat.completions)
        client.responses.create = types.MethodType(patched_responses_sync, client.responses)
        client.embeddings.create = types.MethodType(patched_embeddings_sync, client.embeddings)

    # Add cleanup method to client
    def cleanup_ptc():
        """Clean up bridge (MCP servers are cleaned up by AsyncExitStack)."""
        # Stop bridge if running
        if 'bridge' in client._bridge_cache:
            bridge = client._bridge_cache['bridge']
            try:
                if hasattr(bridge, '_thread') and bridge._thread:
                    bridge.stop_thread()
            except Exception:
                pass
            client._bridge_cache.clear()

        # Clear server cache (servers already cleaned up by context managers)
        client._mcp_server_cache.clear()

    client.cleanup_ptc = cleanup_ptc

    # Register cleanup on exit
    import atexit
    atexit.register(cleanup_ptc)

    return client
