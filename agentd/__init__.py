from agentd.conversation_logger import ConversationLog
from agentd.patch import patch_openai_with_mcp
from agentd.ptc import patch_openai_with_ptc, display_events, display_events_async, TextDelta, CodeExecution, TurnEnd
from agentd.tool_decorator import tool
from agentd.model_proxy import ModelUpstream
from agentd.harness.chat import interrupt, start_tools  # stop a running turn; host tools before any turn
from agentd.harness.chat import background, background_output  # a live session's background jobs
from agentd.harness.chat import to_background  # the command a turn waits on becomes one
from agentd.harness.fork import conversation_turns, fork_conversation  # a conversation without some turns
from agentd.availability import available, available_async, HarnessStatus, ModelInfo
from agentd.sandbox.executor import (
    SandboxExecutor,
    KrunExecutor,
    DockerExecutor,
    SbxExecutor,
    default_executor,
)

__all__ = [
    'ModelUpstream',
    'available',
    'available_async',
    'HarnessStatus',
    'ModelInfo',
    'patch_openai_with_mcp',
    'patch_openai_with_ptc',
    'interrupt',
    'start_tools',
    'background',
    'background_output',
    'to_background',
    'conversation_turns',
    'fork_conversation',
    'display_events',
    'display_events_async',
    'TextDelta',
    'CodeExecution',
    'TurnEnd',
    'tool',
    'ConversationLog',
    # Sandboxes: code and harnesses run here, never on the host.
    'SandboxExecutor',
    'KrunExecutor',     # libkrun microVM (preferred)
    'DockerExecutor',   # Docker container, --network none
    'SbxExecutor',      # Docker Sandboxes (sbx) microVM, network per its sbx policy
    'default_executor',
]
