"""Convert a finished bridge job to a static in-conversation card."""

import os
import re
import uuid
from contextlib import closing
from html import escape
from pathlib import Path
from string import Template

from markdown_it import MarkdownIt

from . import monitor
from .icons import avatar

TEMPLATE = Path(__file__).with_name("workbuddy-card_V1.html")


def textblock(text, question=False):
    if not question:
        md = (
            MarkdownIt("commonmark", {"html": False, "maxNesting": 12})
            .enable("table")
            .disable(["image", "link", "autolink"])
        )
        body = md.render(text)
    else:
        body = escape(text)
    limit = 220 if question else 530
    if len(text) <= limit and text.count(chr(10)) < (5 if question else 11):
        return body
    lead = escape(" ".join(text.split())[: min(115, limit)])
    more = "展开完整提问" if question else "展开完整回复"
    return Template(
        Path(__file__).with_name("long-message.tpl").read_text(encoding="utf8")
    ).substitute(lead=lead, more=more, body=body)


def render(row):
    mode, label, icon = {
        "completed": ("ok", "已完成", "m2.5 8.3 3.4 3.4L13.6 4"),
        "failed": ("error", "未完成", "M8 3v6m0 3v.6"),
        "cancelled": ("paused", "已取消", "M4 4l8 8M4 12l8-8"),
        "interrupted": ("paused", "已中断", "M5 3v10m6-10v10"),
    }[row["status"]]
    prompt = row["prompt"]
    answer = row["answer"] or ""
    if row["error"]:
        answer = (answer + chr(10) * 2 + row["error"]).strip()
    if not answer.strip():
        answer = "没有收到文本回复。"
    elapsed = max(0, round(row["ended"] - row["started"]))
    duration = (
        "不足 1 秒"
        if not elapsed
        else f"{elapsed} 秒"
        if elapsed < 60
        else f"{elapsed // 60} 分" + (f" {elapsed % 60} 秒" if elapsed % 60 else "")
    )
    model = {
        "deepseek-v4.1-flash": "DeepSeek V4.1 Flash",
        "deepseek-v4-flash": "DeepSeek V4 Flash",
    }.get(row["model"], row["model"] or "")
    if len(prompt.encode()) + len(answer.encode()) > 800000:
        raise ValueError("内容过长，请在聊天中提供要点和原文。")
    fields = dict(
        CODEX=avatar("codex"),
        WORKBUDDY=avatar("workbuddy"),
        ID=uuid.uuid4().hex[:14],
        PROMPT=textblock(prompt, True),
        ANSWER=textblock(answer),
        MODEL=escape(model),
        TIME=duration,
        ICON=icon,
        STATUS=label,
        MODE=mode,
        SIZE=" wb-short"
        if mode == "ok" and len(answer.strip()) <= 12 and len(answer.splitlines()) == 1
        else "",
    )
    result = re.sub(
        r"@@([A-Z]+)@@",
        lambda m: fields[m[1]],
        TEMPLATE.read_text(encoding="utf-8-sig"),
    )
    if len(result.encode()) >= 990000:
        raise ValueError("卡片过长，请在聊天中展示。")
    return result


def export(task_id, directory):
    dest = Path(directory).resolve(strict=True)
    root = (
        Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "visualizations"
    ).resolve()
    if not dest.is_dir() or not dest.is_relative_to(root) or dest == root:
        raise ValueError("请选择当前对话的可视化目录。")
    with closing(monitor.connect()) as db:
        row = (
            db.execute("SELECT * FROM jobs WHERE id=?", (task_id,)).fetchone()
            if task_id
            else db.execute(
                "SELECT * FROM jobs ORDER BY started DESC LIMIT 1"
            ).fetchone()
        )
    if not row:
        raise ValueError("本机没有这条任务记录。")
    if not row["ended"] or row["status"] not in monitor.FINAL:
        raise ValueError("任务仍在进行，请等待本次任务结束。")
    fragment = render(row)
    path = dest / ("workbuddy-" + uuid.uuid4().hex[:12] + ".html")
    with path.open("x", encoding="utf8", newline=chr(10)) as f:
        f.write(fragment)
    return dict(
        ok=True, task_id=row["id"], status=row["status"], card_path=path.as_posix()
    )
