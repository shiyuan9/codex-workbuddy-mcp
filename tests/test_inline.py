"""Offline end-to-end checks. No native WorkBuddy requests or existing home data."""

import json
import os
import tempfile
import unittest
import uuid
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from workbuddy_bridge import acp, card, monitor, server
from workbuddy_bridge.transcript import transcript


class LocalHost:
    def __init__(self, *a, **kw):
        pass

    def connect(self):
        pass

    def close(self):
        pass

    def new_session(self, *a):
        return str(uuid.uuid4())

    def configure_session(self, **kw):
        if kw["permission_mode"] != "default":
            raise ValueError("unexpected permission mode")

    def prompt(self, prompt, session_id, event_callback):
        def feed(sid, kind, txt):
            event_callback(
                {
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": kind, "content": {"text": txt}},
                    },
                }
            )

        feed("other-task", "agent_message_chunk", "WRONG")
        feed(session_id, "agent_thought_chunk", "PRIVATE")
        feed(session_id, "agent_message_chunk", "结")
        feed(session_id, "agent_message_chunk", "果")
        return {"result": {"stopReason": "end_turn"}, "title": "Sample"}


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(
            self.stack.enter_context(tempfile.TemporaryDirectory())
        ).resolve()
        self.dest = self.home / "visualizations" / "thread"
        self.dest.mkdir(parents=True)
        enter = self.stack.enter_context
        enter(
            patch.dict(
                os.environ, {"CODEX_HOME": str(self.home), "TEMP": str(self.home)}
            )
        )
        enter(patch.multiple(monitor, HOME=self.home, DB=self.home / "jobs.sqlite"))
        enter(patch.multiple(server, LOG_DIR=self.home, TASKS={}))
        enter(patch("workbuddy_bridge.card.avatar", side_effect=lambda s: s))

    def test_dispatch_through_card(self):
        for name in [
            "discover_desktop_server",
            "spawn_isolated_server",
            "kill_isolated_server",
            "wait_for_task_registration",
            "transcript",
        ]:
            self.stack.enter_context(patch.object(server, name))
        self.stack.enter_context(patch.object(server, "AcpClient", LocalHost))
        task = server.workbuddy_start("hello", cwd=str(self.home))
        self.assertNotIn("sidebar_url", task)
        reply = server.workbuddy_wait(task["task_id"], 10)
        self.assertEqual(reply["state"], "completed", reply)
        self.assertEqual(reply["answer"], "结果")
        result = server.workbuddy_card(str(self.dest), task["task_id"])
        html = Path(result["card_path"]).read_text(encoding="utf8")
        self.assertIn("hello", html)
        self.assertIn("结果", html)
        self.assertNotIn("WRONG", html)
        self.assertNotIn("PRIVATE", html)
        self.assertNotIn("@@", html)
        self.assertIn("row-reverse", html)

    def test_untrusted_and_long_messages(self):
        html = card.render(
            dict(
                status="completed",
                started=0,
                ended=8,
                model="abc",
                error=None,
                prompt="<script>bad()</script>" * 20,
                answer="<img src=x onerror=x>" * 60,
            )
        )
        self.assertNotIn("<script>", html)
        self.assertNotIn("<img", html)
        self.assertIn("展开完整提问", html)
        self.assertIn("展开完整回复", html)

    def test_refuse_unrelated_folder(self):
        self.assertRaises(ValueError, card.export, "x", self.home)

    def test_no_record(self):
        self.assertFalse(server.workbuddy_card(str(self.dest), "missing")["ok"])

    def test_missing_transcript_is_repaired_once(self):
        sid = str(uuid.uuid4())
        args = (sid, str(self.home), "question", "answer", 100, 200)
        root = self.home / "projects"
        self.assertEqual(transcript(*args, root=root), "bridge-text")
        f = next(root.rglob("*.jsonl"))
        first = f.read_bytes()
        self.assertEqual(
            transcript(sid, str(self.home), "new", "new", 100, 200, root=root),
            "existing",
        )
        self.assertEqual(f.read_bytes(), first)
        self.assertIn("answer", first.decode())

    def test_reject_bad_session_id(self):
        self.assertRaises(
            ValueError,
            transcript,
            "../other",
            str(self.home),
            "q",
            "a",
            1,
            2,
            root=self.home,
        )

    def test_local_endpoint_only(self):
        for addr in (
            "https://example.org/api/v1/acp",
            "http://localhost@invalid/api/v1/acp",
        ):
            self.assertRaises(
                acp.WorkBuddyError, acp.DesktopServer, addr, "", "host", "pipe", 1
            )

    def test_current_and_legacy_sidecars(self):
        base = self.home / "wb" / "example"
        base.mkdir(parents=True)
        f = base / "sidecar.pid"
        for suffix in ("", "a1234567"):
            f.write_text(json.dumps(dict(pid=123, controlPipeUuid=suffix)))
            self.assertTrue(
                acp._candidate_sidecars()[0][1].endswith(
                    "control" + ("-" + suffix if suffix else "")
                )
            )
        f.write_text(json.dumps(dict(pid=123, controlPipeUuid="!")))
        self.assertEqual(acp._candidate_sidecars(), [])

    def test_shared_host_is_never_killed(self):
        host = acp.DesktopServer(
            "http://127.0.0.1:8080/api/v1/acp",
            "local",
            "__workbuddy_cli_host__-stub",
            "abc-sidecar-control-a1234567",
            1,
        )
        with patch.object(acp, "_rpc") as rpc:
            self.assertIs(acp.spawn_isolated_server(host, str(self.home)), host)
            acp.kill_isolated_server(host)
            rpc.assert_not_called()
