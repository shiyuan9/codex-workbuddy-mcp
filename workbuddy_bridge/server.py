from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from workbuddy_bridge import monitor
from workbuddy_bridge.acp import (
    AcpClient,
    WorkBuddyError,
    discover_desktop_server,
    kill_isolated_server,
    spawn_isolated_server,
    task_prompt,
)
from workbuddy_bridge.activity_log import ActivityLogger
from workbuddy_bridge.history import (
    register_completed_session,
    wait_for_task_registration,
)
from workbuddy_bridge.identities import compose_identity_prompt, normalize_identity
from workbuddy_bridge.multiplexer import SessionEventChannel
from workbuddy_bridge.review_sessions import (
    REVIEW_IDENTITIES,
    bind_review_session,
    build_rereview_prompt,
    find_review_session,
    normalize_review_target,
    normalize_session_id,
    prepare_review_resume,
    target_sha256,
)
from workbuddy_bridge.transcript import transcript

LOG_DIR = monitor.HOME / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

mcp = FastMCP(
    "codex-workbuddy-mcp",
    instructions="Delegate only requested WorkBuddy tasks. Use the WorkBuddy inline card for the final result. Never open a browser, side panel or separate window. While waiting report progress in chat. No duplicate dispatch.",
    log_level="WARNING",
)


@dataclass
class TaskState:
    task_id: str
    prompt: str
    cwd: str
    identity: str = ""
    model: str = ""
    reasoning_effort: str = ""
    resume_session_id: str = ""
    review_target: str = ""
    resume_review: bool = False
    resumed: bool = False
    previous_sha256: str | None = None
    current_sha256: str | None = None
    state: str = "queued"
    session_id: str | None = None
    history: str = "pending"
    answer: str = ""
    result: Any = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    cancel_requested: bool = False
    client: AcpClient | None = None
    channel: SessionEventChannel | None = None
    condition: threading.Condition = field(default_factory=threading.Condition)


TASKS: dict[str, TaskState] = {}
TASKS_LOCK = threading.Lock()
PROMPT_DISPATCH_INTERVAL_SECONDS = 1.0
PROMPT_DISPATCH_LOCK = threading.Lock()
LAST_PROMPT_DISPATCH_AT = 0.0
CONTINUATION_SESSION_LOCKS: dict[str, threading.Lock] = {}
CONTINUATION_SESSION_LOCKS_LOCK = threading.Lock()


@dataclass
class PromptTransport:
    done: threading.Event = field(default_factory=threading.Event)
    response: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    error: str = ""
    thread: threading.Thread | None = None


def _dispatch_prompt(
    task: TaskState,
    client: AcpClient,
    event_callback: Any,
    prompt: str,
) -> PromptTransport:
    """Atomically create and start one session before releasing the shared host."""
    global LAST_PROMPT_DISPATCH_AT
    transport = PromptTransport()

    def send() -> None:
        try:
            response = client.prompt(
                prompt,
                session_id=task.session_id,
                event_callback=task.channel.feed,
            )
            transport.response = response
            transport.result = response["result"]
        except Exception as exc:
            transport.error = str(exc)
        finally:
            transport.done.set()

    with PROMPT_DISPATCH_LOCK:
        if task.resume_session_id:
            task.session_id = client.load_session(
                task.resume_session_id,
                task.cwd,
            )
        else:
            task.session_id = client.new_session(task.cwd)
        task.channel = SessionEventChannel(
            task.session_id,
            event_callback=event_callback,
        )
        client.configure_session(
            model=task.model or "deepseek-v4.1-flash",
            reasoning_effort=task.reasoning_effort,
            permission_mode="default",
            session_id=task.session_id,
        )
        now = time.monotonic()
        delay = PROMPT_DISPATCH_INTERVAL_SECONDS - (now - LAST_PROMPT_DISPATCH_AT)
        if delay > 0:
            time.sleep(delay)
        LAST_PROMPT_DISPATCH_AT = time.monotonic()
        task.state = "running"
        monitor.safe(monitor.update, task)
        task.started_at = time.time()
        transport.thread = threading.Thread(
            target=send,
            name=f"workbuddy-prompt-{task.task_id}",
            daemon=True,
        )
        transport.thread.start()
        if not task.channel.wait_for_prompt_start(15.0):
            raise WorkBuddyError(
                f"WorkBuddy did not accept prompt for session: {task.session_id}"
            )
    return transport


def _public(task: TaskState) -> dict[str, Any]:
    return {
        "task_id": task.task_id,
        "state": task.state,
        "history": task.history,
        "session_id": task.session_id,
        "cwd": task.cwd,
        "identity": task.identity or None,
        "model": task.model or "deepseek-v4.1-flash",
        "reasoning_effort": task.reasoning_effort or None,
        "resumed": task.resumed,
        "review_target": task.review_target or None,
        "resume_review": task.resume_review,
        "previous_sha256": task.previous_sha256,
        "current_sha256": task.current_sha256,
        "answer": task.answer if task.state == "completed" else "",
        "result": task.result if task.state == "completed" else None,
        "error": task.error,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "started_at": task.started_at,
        "finished_at": task.finished_at,
    }


def _run(task: TaskState, timeout_seconds: float) -> None:
    log_path = LOG_DIR / f"{task.task_id}.jsonl"
    activity_logger = ActivityLogger(log_path, task.cwd, task_id=task.task_id)

    stream = monitor.Stream(task)

    def log_event(event: dict[str, Any]) -> None:
        monitor.safe(stream.feed, event)
        activity_logger.feed(event)
        task.updated_at = time.time()

    client: AcpClient | None = None
    runtime = None
    continuation_session_lock: threading.Lock | None = None
    try:
        task.state = "connecting"
        monitor.safe(monitor.update, task)
        activity_logger.record(
            {
                "activity": "任务已开始",
                "status": "connecting",
            }
        )
        prompt_body = compose_identity_prompt(task.identity, task.prompt)
        if task.resume_session_id:
            with CONTINUATION_SESSION_LOCKS_LOCK:
                continuation_session_lock = CONTINUATION_SESSION_LOCKS.setdefault(
                    task.resume_session_id,
                    threading.Lock(),
                )
            if not continuation_session_lock.acquire(blocking=False):
                raise WorkBuddyError(
                    f"旧会话 {task.resume_session_id} 正在执行另一轮续接任务"
                )
            task.resumed = True
            review_resume = prepare_review_resume(
                session_id=task.resume_session_id,
                identity=task.identity,
                cwd=task.cwd,
                target=task.review_target,
            )
            task.previous_sha256 = review_resume.previous_sha256
            task.current_sha256 = review_resume.current_sha256
            prompt_body = build_rereview_prompt(review_resume, task.prompt)
        elif task.review_target:
            task.current_sha256 = target_sha256(task.review_target)

        desktop = discover_desktop_server()
        runtime = spawn_isolated_server(
            desktop,
            task.cwd,
            model=task.model or "deepseek-v4.1-flash",
            session_id=task.resume_session_id,
        )
        client = AcpClient(runtime, timeout_seconds=timeout_seconds)
        client.connect()
        task.client = client
        transport = _dispatch_prompt(
            task,
            client,
            log_event,
            task_prompt(prompt_body, task.cwd),
        )
        deadline = time.monotonic() + timeout_seconds

        task.state = "observing"
        monitor.safe(monitor.update, task)
        stop_reason = ""
        while time.monotonic() < deadline:
            stop_reason = task.channel.wait_for_end(
                min(0.25, max(0.0, deadline - time.monotonic()))
            )
            if stop_reason:
                break
            if transport.done.is_set():
                if transport.error:
                    raise WorkBuddyError(transport.error)
                transport_stop_reason = str(
                    (transport.result or {}).get("stopReason") or ""
                )
                if transport_stop_reason:
                    stop_reason = transport_stop_reason
                    break
        if not stop_reason:
            raise WorkBuddyError(
                f"Timed out waiting for session_end: {task.session_id}"
            )
        if stop_reason == "cancelled":
            task.state = "cancelled"
            task.error = "WorkBuddy cancelled the prompt"
            return
        if stop_reason != "end_turn":
            raise WorkBuddyError(
                f"WorkBuddy session ended with stopReason={stop_reason}"
            )

        transport.done.wait(5.0)
        task.result = transport.result or {"transportError": transport.error}
        transport_stop_reason = str((task.result or {}).get("stopReason") or "")
        task.result = {
            **(task.result or {}),
            "stopReason": stop_reason,
            "transportStopReason": transport_stop_reason or None,
            "transportError": transport.error or None,
        }

        title = task.channel.wait_for_title() or str(
            (transport.response or {}).get("title") or ""
        )
        task.answer = task.channel.answer() or str(
            (transport.response or {}).get("answer") or ""
        )
        try:
            registered = wait_for_task_registration(task.session_id)
            if task.resumed:
                task.history = "native-resume-unverified"
            else:
                task.history = transcript(
                    task.session_id,
                    task.cwd,
                    task.prompt,
                    task.answer,
                    int((task.started_at or task.created_at) * 1000),
                    int(time.time() * 1000),
                    title,
                )
            if not registered and task.history != "empty-existing":
                register_completed_session(
                    task.session_id, task.cwd, generated_title=title
                )
        except Exception as exc:
            # Report persistence separately so a completed job isn't retried.
            task.history = f"history unavailable: {type(exc).__name__}: {exc}"
        if task.review_target and task.identity in REVIEW_IDENTITIES:
            bind_review_session(
                session_id=task.session_id,
                identity=task.identity,
                cwd=task.cwd,
                target=task.review_target,
                baseline_sha256=task.current_sha256
                or target_sha256(task.review_target),
            )
        task.state = "completed"
    except Exception as exc:
        task.state = "failed"
        task.error = str(exc)
        activity_logger.terminal(
            "任务执行失败",
            status=type(exc).__name__,
            session_id=task.session_id,
        )
    finally:
        if client:
            client.close()
        if runtime:
            try:
                kill_isolated_server(runtime)
            except Exception:
                pass
        if continuation_session_lock and continuation_session_lock.locked():
            continuation_session_lock.release()
        activity_logger.close()
        task.client = None
        task.channel = None
        task.updated_at = time.time()
        task.finished_at = task.updated_at
        monitor.safe(monitor.update, task, task.answer or "".join(stream.parts))
        with task.condition:
            task.condition.notify_all()


@mcp.tool()
def workbuddy_status(task_id: str = "") -> dict[str, Any]:
    """Check WorkBuddy desktop connectivity, or inspect one dispatched task."""
    if task_id:
        with TASKS_LOCK:
            task = TASKS.get(task_id)
        if not task:
            return {"ok": False, "error": f"Unknown task_id: {task_id}"}
        return {"ok": True, **_public(task)}
    try:
        server = discover_desktop_server()
        return {
            "ok": True,
            "connected": True,
            "endpoint": server.acp_endpoint,
            "sidecar_pid": server.sidecar_pid,
            "host_session_id": server.session_host_id,
            "runtime": "desktop"
            if "-sidecar-control-" in server.sidecar_pipe
            else "isolated",
            "event_routing": "connection_per_task"
            if "-sidecar-control-" in server.sidecar_pipe
            else "isolated_runtime_per_task",
        }
    except Exception as exc:
        return {"ok": False, "connected": False, "error": str(exc)}


@mcp.tool()
def workbuddy_start(
    prompt: str,
    cwd: str = "",
    timeout_seconds: int = 300,
    model: str = "",
    reasoning_effort: str = "",
    identity: str = "",
    resume_session_id: str = "",
    review_target: str = "",
    resume_review: bool = False,
) -> dict[str, Any]:
    """Start an authorized WorkBuddy task once. Wait on this task_id. Use workbuddy_card and the visualize skill for a single final inline card in the chat. No browser or popup."""
    working_dir = Path(cwd or Path.cwd()).resolve()
    if not working_dir.is_dir():
        return {"ok": False, "error": f"cwd is not a directory: {working_dir}"}
    if not prompt.strip():
        return {"ok": False, "error": "prompt must not be empty"}
    try:
        canonical_identity = normalize_identity(identity)
        canonical_resume_session_id = (
            normalize_session_id(resume_session_id) if resume_session_id.strip() else ""
        )
        canonical_review_target = (
            normalize_review_target(review_target, str(working_dir))
            if review_target.strip()
            else ""
        )
        if resume_review and canonical_identity not in REVIEW_IDENTITIES:
            raise ValueError("resume_review 只能与 S1、S2、S3 一起使用")
        if resume_review and not canonical_resume_session_id:
            if not canonical_review_target:
                raise ValueError("自动复审时必须提供 review_target")
            canonical_resume_session_id = find_review_session(
                canonical_identity,
                str(working_dir),
                canonical_review_target,
            )
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if canonical_resume_session_id:
        if canonical_identity not in REVIEW_IDENTITIES:
            return {
                "ok": False,
                "error": "只有 S1、S2、S3 支持复用旧审查会话",
            }
        if not canonical_review_target:
            return {
                "ok": False,
                "error": "复用旧审查会话时必须提供 review_target",
            }
    if canonical_review_target and canonical_identity not in REVIEW_IDENTITIES:
        return {
            "ok": False,
            "error": "review_target 只能与 S1、S2、S3 审查身份一起使用",
        }
    task_id = f"wb-{uuid.uuid4().hex[:12]}"
    task = TaskState(
        task_id=task_id,
        prompt=prompt,
        cwd=str(working_dir),
        identity=canonical_identity,
        model=model.strip(),
        reasoning_effort=reasoning_effort.strip(),
        resume_session_id=canonical_resume_session_id,
        review_target=canonical_review_target,
        resume_review=bool(
            canonical_resume_session_id and canonical_identity in REVIEW_IDENTITIES
        ),
    )
    with TASKS_LOCK:
        TASKS[task_id] = task
    tracked = monitor.safe(monitor.register, task)
    thread = threading.Thread(
        target=_run, args=(task, float(timeout_seconds)), daemon=True
    )
    thread.start()
    return {
        "ok": True,
        "card_tracked": tracked,
        "display": "inline card",
        "task_id": task_id,
        "state": task.state,
        "history": task.history,
        "cwd": task.cwd,
        "resume_session_id": task.resume_session_id or None,
        "review_target": task.review_target or None,
        "resume_review": task.resume_review,
        "model": task.model or "deepseek-v4.1-flash",
        "reasoning_effort": task.reasoning_effort or None,
    }


@mcp.tool()
def workbuddy_wait(task_id: str, timeout_seconds: int = 55) -> dict[str, Any]:
    """Wait briefly for a WorkBuddy task; returns current state on timeout."""
    with TASKS_LOCK:
        task = TASKS.get(task_id)
    if not task:
        return {"ok": False, "error": f"Unknown task_id: {task_id}"}
    if task.state not in {"completed", "failed", "cancelled"}:
        with task.condition:
            task.condition.wait(timeout=max(0, min(timeout_seconds, 55)))
    return {"ok": True, **_public(task)}


@mcp.tool()
def workbuddy_cancel(task_id: str) -> dict[str, Any]:
    """Request cancellation of a running WorkBuddy task."""
    with TASKS_LOCK:
        task = TASKS.get(task_id)
    if not task:
        return {"ok": False, "error": f"Unknown task_id: {task_id}"}
    client = task.client
    if not client or not task.session_id:
        return {
            "ok": False,
            "state": task.state,
            "error": "Task is not cancellable right now",
        }
    try:
        client.notify("session/cancel", {"sessionId": task.session_id})
        task.cancel_requested = True
        task.state = "cancelling"
        monitor.safe(monitor.update, task)
        task.updated_at = time.time()
        return {"ok": True, **_public(task)}
    except WorkBuddyError as exc:
        return {"ok": False, "state": task.state, "error": str(exc)}


@mcp.tool()
def workbuddy_card(visualization_dir: str, task_id: str = "") -> dict[str, Any]:
    """Render one finished task for the current chat. Pass the exact .codex/visualizations thread directory from workspace roots and the dispatch task_id. Omit task_id only to review the most recent task. Use visualize with the returned card_path in this turn's final answer. No new dispatch or windows."""
    try:
        from workbuddy_bridge.card import export

        return export(task_id, visualization_dir)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def workbuddy_list() -> dict[str, Any]:
    """List tasks known to this bridge process."""
    with TASKS_LOCK:
        tasks = list(TASKS.values())
    return {"ok": True, "tasks": [_public(task) for task in tasks]}


if __name__ == "__main__":
    mcp.run(transport="stdio")
