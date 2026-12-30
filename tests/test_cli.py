"""Test the real stdio boundaries without a login, external model or desktop."""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
import uuid
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

from workbuddy_bridge import cli, cli_history, monitor, server
from workbuddy_bridge.acp import WorkBuddyError

SCHEMA = """
CREATE TABLE sessions (
  id TEXT PRIMARY KEY, cwd TEXT, user_id TEXT, title TEXT, status TEXT,
  created_at INTEGER, updated_at INTEGER, last_activity_at INTEGER,
  deleted_at INTEGER, is_playground INTEGER, source_mode TEXT, transport TEXT
);
INSERT INTO sessions(id, user_id, is_playground) VALUES('old', 'a', 1);
"""

FAKE = """
import sys,json,uuid
from pathlib import Path
sid=str(uuid.uuid4())
def send(**fields):
    print(json.dumps(dict(jsonrpc='2.0',**fields)),flush=True)
def read():
    return json.loads(sys.stdin.readline())
assert sys.argv[sys.argv.index('--tools')+1]==''
assert '--strict-mcp-config' in sys.argv
assert read()['method']=='initialize'
send(id=1,result={'protocolVersion':1})
assert read()['method']=='session/new'
send(id=2,result={'sessionId':sid,'models':{'currentModelId':'sample'}})
req=read()
assert req['method']=='session/prompt'
assert req['params']['sessionId']==sid
with Path('calls').open('a') as f: f.write('1')
if Path('fail').exists():
    send(id=3,error={'code':-1,'message':'private diagnostics'})
    sys.exit()
send(id=17,method='session/request_permission',params={})
assert read()['result']['outcome']['outcome']=='cancelled'
for ident,kind,text in [
    ('other','agent_message_chunk','foreign'),
    (sid,'agent_thought_chunk','private'),
    (sid,'agent_message_chunk','he'),
    (sid,'agent_message_chunk','llo')]:
    send(method='session/update',params={'sessionId':ident,'update':{
        'sessionUpdate':kind,'content':{'type':'text','text':text}}})
send(id=3,result={'stopReason':'cancelled' if Path('cancel').exists() else 'end_turn'})
"""


class CliTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        self.root = Path(enter(tempfile.TemporaryDirectory())).resolve()
        enter(
            patch.dict(
                os.environ,
                {
                    "WORKBUDDY_CONFIG_DIR": str(self.root),
                    "CODEX_HOME": str(self.root),
                    "WB_CLI_SYNC": "1",
                },
            )
        )
        self.db = cli_history.desktop_db()
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript(SCHEMA)
        self.sid = str(uuid.uuid4())
        self.snap = cli_history.account_snapshot()[0]
        enter(patch.multiple(server, LOG_DIR=self.root, TASKS={}))
        enter(patch.multiple(monitor, HOME=self.root, DB=self.root / "jobs.sqlite"))
        script = self.root / "fake.py"
        script.write_text(FAKE, encoding="utf8")
        self.command = enter(
            patch.object(cli, "command", return_value=[sys.executable, str(script)])
        )
        self.desktop = enter(
            patch.object(
                server, "discover_desktop_server", side_effect=WorkBuddyError("offline")
            )
        )
        enter(patch("workbuddy_bridge.card.avatar", side_effect=lambda s: s))

    def sql(self, query, params=()):
        with closing(sqlite3.connect(self.db)) as db, db:
            return db.execute(query, params).fetchall()

    def add(self):
        return cli_history.save(
            self.snap, self.sid, str(self.root), "q", "a", 1, 2, "title"
        )

    def dispatch(self, **kwargs):
        job = server.workbuddy_start("example", cwd=str(self.root), **kwargs)
        return server.workbuddy_wait(job["task_id"], 15)

    def test_auto_uses_cli_syncs_and_renders(self):
        status = server.workbuddy_status()
        self.assertTrue(status["cli_available"])
        self.assertFalse(status["connected"])
        result = self.dispatch()
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(result["answer"], "hello")
        self.assertEqual(result["runtime"], "cli")
        self.assertEqual(result["history"], "desktop-synced")
        self.assertEqual((self.root / "calls").read_text(), "1")
        path = next((self.root / "projects").glob("*/*.jsonl"))
        self.assertEqual(path.stem, result["session_id"])
        messages = [
            json.loads(line) for line in path.read_text(encoding="utf8").splitlines()
        ]
        self.assertEqual(
            [m["content"][0]["text"] for m in messages if m["type"] == "message"],
            ["example", "hello"],
        )
        self.assertEqual(
            self.sql(
                "SELECT title,user_id,transport,is_playground FROM sessions WHERE id=?",
                (path.stem,),
            ),
            [("example", "a", "local", 1)],
        )
        target = self.root / "visualizations" / "thread"
        target.mkdir(parents=True)
        card = server.workbuddy_card(str(target), result["task_id"])
        html = Path(card["card_path"]).read_text(encoding="utf8")
        self.assertIn("CLI · sample", html)
        self.assertIn("hello", html)
        self.assertNotIn("foreign", html)
        self.assertNotIn("private", html)

    def test_force_cli_and_disable_sync(self):
        with patch.dict(os.environ, {"WB_CLI_SYNC": "0"}):
            result = self.dispatch(transport="cli")
        self.desktop.assert_not_called()
        self.assertEqual(result["history"], "disabled")
        self.assertEqual(result["answer"], "hello")
        self.assertFalse((self.root / "projects").exists())

    def test_desktop_only_never_launches_cli(self):
        self.assertEqual(self.dispatch(transport="desktop")["state"], "failed")
        self.command.assert_not_called()

    def test_no_fallback_after_desktop_connection_started(self):
        self.desktop.side_effect = None
        with patch.object(
            server, "spawn_isolated_server", side_effect=WorkBuddyError("offline")
        ):
            self.assertEqual(self.dispatch()["state"], "failed")
        self.command.assert_not_called()

    def test_rpc_failure_never_replays(self):
        (self.root / "fail").touch()
        result = self.dispatch()
        self.assertEqual(result["state"], "failed")
        self.assertNotIn("private diagnostics", result["error"])
        self.assertEqual((self.root / "calls").read_text(), "1")
        self.assertFalse((self.root / "projects").exists())

    def test_cancelled_is_not_synchronized(self):
        (self.root / "cancel").touch()
        self.assertEqual(self.dispatch()["state"], "cancelled")
        self.assertFalse((self.root / "projects").exists())

    def test_no_silent_model_change(self):
        self.assertEqual(self.dispatch(model="other")["state"], "failed")
        self.assertFalse((self.root / "calls").exists())

    def test_missing_db_does_not_lose_answer(self):
        self.db.unlink()
        result = self.dispatch()
        self.assertEqual(result["history"], "desktop-missing")
        self.assertEqual(result["answer"], "hello")
        self.assertFalse(self.db.exists())

    def test_write_failure_does_not_lose_answer_or_leave_index(self):
        with patch.object(cli_history, "transcript", side_effect=OSError("disk full")):
            result = self.dispatch()
        self.assertEqual(result["answer"], "hello")
        self.assertIn("history unavailable", result["history"])
        self.assertEqual(self.sql("SELECT id FROM sessions"), [("old",)])
        self.assertEqual((self.root / "calls").read_text(), "1")

    def test_never_overwrite_or_resurrect(self):
        self.assertEqual(self.add(), "desktop-synced")
        self.sql("UPDATE sessions SET deleted_at=3 WHERE id=?", (self.sid,))
        self.assertEqual(self.add(), "existing-index")
        self.assertEqual(
            self.sql("SELECT deleted_at FROM sessions WHERE id=?", (self.sid,)), [(3,)]
        )

    def test_existing_file_only_is_preserved(self):
        target = self.root / "projects" / "other" / (self.sid + ".jsonl")
        target.parent.mkdir(parents=True)
        target.write_bytes(b"keep")
        self.assertEqual(self.add(), "existing-transcript")
        self.assertEqual(target.read_bytes(), b"keep")
        self.assertEqual(self.sql("SELECT id FROM sessions"), [("old",)])

    def test_ambiguous_account(self):
        self.sql("INSERT INTO sessions(id,user_id) VALUES ('second','b')")
        self.assertEqual(cli_history.account_snapshot(), (None, "account-uncertain"))
        self.assertEqual(self.add(), "account-uncertain")

    def test_account_changed_during_request(self):
        self.sql("UPDATE sessions SET user_id='b'")
        self.assertEqual(self.add(), "account-uncertain")
        self.assertFalse((self.root / "projects").exists())

    def test_late_timer_cannot_open_database_after_finish(self):
        stream = monitor.Stream(None)
        with patch.object(monitor, "update") as write:
            stream.close()
            stream.flush()
            write.assert_not_called()

    def test_invalid_transport(self):
        self.assertFalse(server.workbuddy_start("example", transport="bad")["ok"])

    def test_unsupported_role_is_not_silently_ignored(self):
        result = self.dispatch(transport="cli", identity="S1")
        self.assertEqual(result["state"], "failed")
        self.command.assert_not_called()

    def test_no_cli_or_desktop(self):
        self.command.return_value = None
        self.assertFalse(server.workbuddy_status()["ok"])
        self.assertEqual(self.dispatch()["state"], "failed")
        self.assertFalse((self.root / "calls").exists())
