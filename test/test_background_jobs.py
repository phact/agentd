"""
A live Claude Code session's background jobs (agentd.harness.claude_live): a record per
task the CLI lists, how each ended, and the harness handing them to ``on_background``.
The CLI's side (and reading a job's output) is live, in test_claude_live.
"""
from types import SimpleNamespace

from agentd import background
from agentd.harness.claude_code import ClaudeCodeHarness
from agentd.harness.claude_live import JOBS_KEPT, ClaudeProcess

SID = "d570e9bd"


def _system(sub, **kw):
    return {"type": "system", "subtype": sub, "session_id": SID, **kw}


def _listed(*tasks):
    return _system("background_tasks_changed", tasks=[
        {"task_id": t, "task_type": kind, "description": what, **more} for t, kind, what, *rest in tasks
        for more in [rest[0] if rest else {}]])


def _proc(**kw):
    return ClaudeProcess(None, [], cwd="/", env={}, **kw)


def test_a_job_per_background_task_and_how_it_ended():
    seen = []
    proc = _proc(on_background=lambda p: seen.append([(j["id"], j["status"]) for j in p.jobs()]))
    proc._on_line(_listed(("b1", "local_bash", "make render"), ("a1", "local_agent", "Look into it"),
                          ("h1", "local_bash", "housekeeping", {"ambient": True})), b"")
    assert [(j["id"], j["type"], j["description"], j["status"]) for j in proc.jobs()] == [
        ("b1", "shell", "make render", "running"), ("a1", "agent", "Look into it", "running")]
    assert proc.busy and len(proc.background) == 3, "what keeps the process is the CLI's own list"
    proc._on_line(_system("task_started", task_id="f1", description="in the foreground", is_backgrounded=False), b"")
    assert len(proc.jobs()) == 2, "a foreground task isn't one"
    proc._on_line(_listed(("a1", "local_agent", "Look into it")), b"")
    b1 = proc.jobs()[0]
    assert b1["status"] == "ended" and b1["ended"] >= b1["started"], "gone from the list: over, how isn't said yet"
    proc._on_line(_system("task_updated", task_id="b1", patch={"status": "failed", "end_time": 1}), b"")
    proc._on_line(_system("task_notification", task_id="b1", status="failed", summary="make render failed (exit 2)",
                          output_file="/tmp/b1.output"), b"")
    assert (proc.jobs()[0]["status"], proc.jobs()[0]["summary"]) == ("failed", "make render failed (exit 2)")
    proc._on_line(_system("task_updated", task_id="a1", patch={"status": "killed"}), b"")
    proc._on_line(_listed(), b"")
    assert proc.jobs()[1]["status"] == "stopped" and not proc.background
    assert seen == [[("b1", "running"), ("a1", "running")], [("b1", "ended"), ("a1", "running")],
                    [("b1", "failed"), ("a1", "running")], [("b1", "failed"), ("a1", "running")],  # how, then its summary
                    [("b1", "failed"), ("a1", "stopped")]], "once per change"


def test_jobs_end_with_their_process_and_old_ones_go():
    proc = _proc()
    for i in range(JOBS_KEPT + 5):
        proc._on_line(_listed((f"b{i}", "local_bash", f"job {i}")), b"")
    proc._on_line(_listed(("last", "local_bash", "still going")), b"")
    jobs = proc.jobs()
    assert len(jobs) == JOBS_KEPT + 1 and jobs[0]["id"] == "b5" and jobs[-1]["status"] == "running"
    proc._closed()
    last = proc.jobs()[-1]
    assert (last["status"], last["summary"]) == ("stopped", "its session ended")


def test_a_resumed_task_is_a_job_again():
    proc = _proc()
    proc._on_line(_listed(("a1", "local_agent", "Look into it")), b"")
    proc._on_line(_listed(), b"")
    proc._on_line(_system("task_notification", task_id="a1", status="completed", summary="found it"), b"")
    proc._on_line(_listed(("a1", "local_agent", "Look into it")), b"")
    assert [(j["status"], j["summary"], j["ended"]) for j in proc.jobs()] == [("running", "", None)]


def test_the_harness_hands_them_on():
    got = []
    harness = ClaudeCodeHarness(None, on_background=lambda sid, jobs: got.append((sid, [j["id"] for j in jobs])))
    proc = _proc(**{k: v for k, v in harness._callbacks().items() if k != "idle"})
    proc._on_line(_listed(("b1", "local_bash", "make render")), b"")
    assert got == [(SID, ["b1"])] and harness._live[SID] is proc
    client = SimpleNamespace(_harness_objs={"claude-code": harness})
    assert [(j["id"], j["session_id"]) for j in background(client)] == [("b1", SID)]
    assert background(client, "another session") == []
