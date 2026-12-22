"""Create a desktop-readable text transcript only if the native host omitted it."""

import json
import os
import re
import tempfile
import uuid
from pathlib import Path

from workbuddy_bridge.history import workbuddy_database_path


def transcript(sid, cwd, prompt, answer, started, finished, title="", root=None):
    if str(uuid.UUID(sid)) != sid or not prompt.strip() or not answer.strip():
        raise ValueError("Invalid session or empty message")
    cwd = str(Path(cwd).resolve())
    root = Path(root or workbuddy_database_path().parent / "projects").resolve()
    slug = re.sub(r"[:\\/]+", "-", cwd).rstrip("-")
    if not slug or slug in (".", ".."):
        raise ValueError("Invalid project")
    base = (root / slug).resolve()
    if base.parent != root:
        raise ValueError("Unsafe project directory")
    base.mkdir(parents=True, exist_ok=True)
    path = base / (sid + ".jsonl")
    if path.exists():
        return "existing" if path.stat().st_size else "empty-existing"

    def uid():
        return str(uuid.uuid4())

    req = uuid.uuid4().hex
    user, assistant = uid(), uid()
    common = dict(cwd=cwd, sessionId=sid)
    events = [
        dict(
            **common,
            type="message",
            role="user",
            id=user,
            timestamp=started,
            content=[dict(type="input_text", text=prompt)],
            providerData=dict(startsNewUserRequest=True, conversationRequestId=req),
        )
    ]
    if title:
        events.append(
            dict(**common, id=uid(), type="ai-title", timestamp=started, aiTitle=title)
        )
    events += [
        dict(
            **common,
            type="message",
            role="assistant",
            id=assistant,
            parentId=user,
            timestamp=finished,
            status="completed",
            content=[dict(type="output_text", text=answer)],
            providerData=dict(conversationRequestId=req, messageId=assistant),
        ),
        dict(
            type="acp-terminal-state",
            id=uid(),
            parentId=assistant,
            timestamp=finished,
            requestId=req,
            rootRequestId=req,
            attempt=1,
            stopReason="end_turn",
            cwd=cwd,
            providerData=dict(skipRun=True, acpTerminalState=True, finishReason="stop"),
        ),
    ]
    with tempfile.NamedTemporaryFile(dir=base, delete=False) as f:
        tmp = Path(f.name)
        try:
            for event in events:
                f.write((json.dumps(event, ensure_ascii=False) + "\n").encode("utf8"))
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.link(tmp, path)
    except FileExistsError:
        return "existing"
    finally:
        tmp.unlink(missing_ok=True)
    return "bridge-text"
