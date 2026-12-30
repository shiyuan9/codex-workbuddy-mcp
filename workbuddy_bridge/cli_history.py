"""Insert only the current CLI job into a single-account desktop profile."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import uuid
from contextlib import closing
from pathlib import Path

from .transcript import transcript


def desktop_db():
    # Never treat the CLI profile as the desktop profile.
    root = Path(os.getenv("WORKBUDDY_CONFIG_DIR") or Path.home() / ".workbuddy")
    return root.expanduser().resolve() / "workbuddy.db"


def _account(db):
    users = db.execute("""SELECT DISTINCT user_id FROM sessions
        WHERE user_id IS NOT NULL AND trim(user_id) <> '' LIMIT 2""").fetchall()
    if len(users) != 1:
        return None
    owner = users[0][0]
    active = db.execute(
        """SELECT 1 FROM sessions WHERE user_id=? AND
        is_playground=1 AND deleted_at IS NULL LIMIT 1""",
        (owner,),
    ).fetchone()
    return owner if active else None


def account_snapshot():
    """Check again inside the write transaction after the model replies."""
    if os.getenv("WB_CLI_SYNC", "1") != "1":
        return None, "disabled"
    path = desktop_db()
    if not path.is_file():
        return None, "desktop-missing"
    try:
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as db:
            owner = _account(db)
    except (sqlite3.Error, OSError):
        return None, "desktop-unavailable"
    if not owner:
        return None, "account-uncertain"
    return (path, owner), "pending"


def save(snapshot, sid, cwd, prompt, answer, started, ended, title):
    if not answer.strip():
        return "no-answer"
    if str(uuid.UUID(sid)) != sid:
        raise ValueError("Invalid CLI session id")
    path, owner = snapshot
    root = path.parent / "projects"
    if root.resolve().parent != path.parent:
        raise ValueError("Invalid projects directory")
    if path != desktop_db():
        return "account-uncertain"
    title = " ".join((title or prompt).split())[:72] or "WorkBuddy Code"
    with closing(
        sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=3)
    ) as db:
        db.execute("BEGIN IMMEDIATE")
        if _account(db) != owner:
            return "account-uncertain"
        if db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
            return "existing-index"
        if next(root.glob(f"*/{sid}.jsonl"), None):
            return "existing-transcript"
        db.execute(
            """INSERT INTO sessions
            (id,cwd,user_id,title,status,created_at,updated_at,last_activity_at,
             is_playground,source_mode,transport)
            VALUES(?,?,?,?,'completed',?,?,?,1,'working','local')""",
            (sid, cwd, owner, title, started, ended, ended),
        )
        # Stage beside the database. Publish the complete text without replacing
        # anything, and remove only our own link if the SQLite commit fails.
        with tempfile.TemporaryDirectory(dir=path.parent, prefix="wb-import-") as stage:
            transcript(sid, cwd, prompt, answer, started, ended, title, root=stage)
            src = next(Path(stage).glob(f"*/{sid}.jsonl"))
            dest = root / src.parent.name / src.name
            if dest.parent.resolve().parent != root.resolve():
                raise ValueError("Invalid project directory")
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.link(src, dest)
            try:
                db.commit()
            except sqlite3.Error:
                if db.in_transaction and dest.exists() and dest.samefile(src):
                    dest.unlink()
                raise
    return "desktop-synced"
