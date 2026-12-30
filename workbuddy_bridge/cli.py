"""One independent CodeBuddy ACP process per text request. No desktop UI."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

from .acp import WorkBuddyError


def command() -> list[str] | None:
    """Resolve the npm entry directly. Don't execute a batch file or search cwd."""
    bins = [Path(p.strip('"')) for p in os.get_exec_path() if p]
    bins = [p for p in bins if p.is_absolute()]
    node = next((p / "node.exe" for p in bins if (p / "node.exe").is_file()), None)
    if node:
        for folder in bins:
            script = folder / "node_modules/@tencent-ai/codebuddy-code/bin/codebuddy"
            if script.is_file() and (folder / "codebuddy.cmd").is_file():
                return [str(node), str(script)]
    return None


class CliClient:
    def __init__(self, cwd: str, model: str, timeout: float):
        cmd = command()
        if not cmd:
            raise WorkBuddyError(
                "没有找到 npm 版 CodeBuddy CLI 和 Node.js，请检查 PATH。"
            )
        cmd = [
            *cmd,
            "--acp",
            "--acp-transport",
            "stdio",
            "--permission-mode",
            "default",
            "--tools",
            "",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--setting-sources",
            "user",
        ]
        if model:
            cmd.extend(["--model", model])
        self.deadline = time.monotonic() + timeout
        self.lock = threading.Lock()
        self.messages = queue.Queue()
        self.process = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    self.messages.put(msg)
        finally:
            self.messages.put(None)

    def _send(self, **message):
        with self.lock:
            try:
                self.process.stdin.write(
                    json.dumps({"jsonrpc": "2.0", **message}) + "\n"
                )
                self.process.stdin.flush()
            except (OSError, ValueError) as exc:
                raise WorkBuddyError("CLI 通道已关闭") from exc

    def notify(self, method, params):
        self._send(method=method, params=params)

    def request(self, number, method, params, feed=None):
        if time.monotonic() >= self.deadline:
            raise WorkBuddyError("CLI 请求超时")
        self._send(id=number, method=method, params=params)
        while True:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise WorkBuddyError(f"CLI {method} 超时")
            try:
                msg = self.messages.get(timeout=remaining)
            except queue.Empty:
                raise WorkBuddyError(f"CLI {method} 超时") from None
            if msg is None:
                raise WorkBuddyError("CLI 已退出，请检查 CodeBuddy 版本与登录状态")
            if "method" in msg:
                if "id" in msg:
                    if msg["method"] == "session/request_permission":
                        self._send(
                            id=msg["id"], result={"outcome": {"outcome": "cancelled"}}
                        )
                    else:
                        self._send(
                            id=msg["id"],
                            error={"code": -32601, "message": "Not supported"},
                        )
                elif feed and msg["method"] == "session/update":
                    update = (msg.get("params") or {}).get("update") or {}
                    if update.get("sessionUpdate") in (
                        "agent_message_chunk",
                        "session_info_update",
                    ):
                        feed(msg)
                continue
            if msg.get("id") != number:
                continue
            if "error" in msg:
                code = (msg.get("error") or {}).get("code")
                raise WorkBuddyError(
                    f"CLI {method} 失败（{code}），请检查登录状态、模型和额度"
                )
            return msg.get("result") or {}

    def new_session(self, cwd):
        init = self.request(
            1,
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "codex-workbuddy-mcp", "version": "1.1.0"},
            },
        )
        if init.get("protocolVersion") != 1:
            raise WorkBuddyError("不支持的 CLI ACP 版本")
        session = self.request(2, "session/new", {"cwd": cwd, "mcpServers": []})
        model = (session.get("models") or {}).get("currentModelId")
        if not model:
            model = next(
                (
                    c.get("currentValue")
                    for c in session.get("configOptions") or []
                    if c.get("category") == "model"
                ),
                None,
            )
        return session["sessionId"], model

    def prompt(self, sid, prompt, feed):
        return self.request(
            3,
            "session/prompt",
            {"sessionId": sid, "prompt": [{"type": "text", "text": prompt}]},
            feed,
        ).get("stopReason")

    def close(self):
        proc = self.process
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
        self.reader.join(timeout=1)
        proc.stdout.close()
