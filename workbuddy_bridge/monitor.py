"""Local event store. No HTTP listener or third-party service."""

import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

HOME = Path(os.getenv("WB_MONITOR_DIR") or Path.home() / ".codex-workbuddy-mcp")
DB = HOME / "jobs.sqlite"
FINAL = ("completed", "failed", "cancelled", "interrupted")


def connect():
    HOME.mkdir(exist_ok=True, parents=True)
    c = sqlite3.connect(DB, timeout=1.5)
    c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE IF NOT EXISTS jobs(
      id TEXT PRIMARY KEY, prompt TEXT, answer TEXT, model TEXT, status TEXT,
      started REAL, ended REAL, error TEXT, pid INTEGER, seq INTEGER, detail TEXT)""")
    c.execute(
        "CREATE TABLE IF NOT EXISTS focus (k INTEGER PRIMARY KEY, id TEXT, n INTEGER)"
    )
    return c


def focus(task_id=""):
    with closing(connect()) as db, db:
        db.execute(
            "INSERT OR REPLACE INTO focus VALUES(1,?,?)", (task_id, time.time_ns())
        )


def register(t):
    with closing(connect()) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                t.task_id,
                t.prompt,
                "",
                t.model or "",
                t.state,
                t.created_at,
                None,
                "",
                os.getpid(),
                1,
                "",
            ),
        )
        db.execute(
            "DELETE FROM jobs WHERE ended IS NOT NULL AND id NOT IN (SELECT id FROM jobs ORDER BY started DESC LIMIT 30)"
        )
    focus(t.task_id)


def update(t, text="", detail=""):
    with closing(connect()) as db, db:
        db.execute(
            """UPDATE jobs SET status=?,answer=CASE WHEN ?!='' THEN ? ELSE answer END,
          error=?,ended=?,seq=seq+1,detail=?,model=? WHERE id=? AND ended IS NULL""",
            (
                t.state,
                text,
                text,
                t.error or "",
                t.finished_at,
                detail,
                ("CLI · " if getattr(t, "runtime", "") == "cli" else "")
                + (t.model or ""),
                t.task_id,
            ),
        )


def safe(fn, *args):
    try:
        fn(*args)
        return True
    except Exception as exc:
        try:
            (HOME / "last-error.txt").write_text(
                time.ctime() + " " + fn.__name__ + " " + type(exc).__name__,
                encoding="utf8",
            )
        except Exception:
            pass
        return False


class Stream:
    def __init__(self, t):
        self.task = t
        self.last = 0
        self.parts = []
        self.lock = threading.RLock()
        self.pending = None
        self.detail = ""
        self.closed = False

    def close(self):
        with self.lock:
            self.closed = True
            if self.pending:
                self.pending.cancel()
                self.pending = None

    def flush(self):
        with self.lock:
            if self.closed:
                return
            self.pending = None
            self.last = time.monotonic()
            safe(update, self.task, "".join(self.parts), self.detail)

    def feed(self, event):
        with self.lock:
            if not self.closed:
                self.accept(event)

    def accept(self, event):
        from workbuddy_bridge.acp import _message_text

        chunk = _message_text(event)
        if chunk:
            self.parts.append(chunk)
            self.detail = ""
        else:
            kind = ((event.get("params") or {}).get("update") or {}).get(
                "sessionUpdate"
            )
            if kind == "tool_call":
                self.detail = "正在使用工具"
            elif kind == "session_end":
                self.detail = "正在保存"
            else:
                return
        now = time.monotonic()
        if now - self.last > 0.14 or self.detail == "正在保存":
            if self.pending:
                self.pending.cancel()
            self.flush()
        elif not self.pending:
            self.pending = threading.Timer(0.15, self.flush)
            self.pending.daemon = True
            self.pending.start()
