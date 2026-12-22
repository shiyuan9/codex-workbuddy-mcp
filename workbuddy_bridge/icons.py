"""Load avatars from installed desktop applications; distribute no vendor assets."""

from __future__ import annotations

import base64
import json
import os
import struct
import subprocess
from functools import lru_cache
from pathlib import Path

MAX_BYTES = 100_000


def codex_icon() -> bytes:
    if os.name != "nt":
        return b""
    command = (
        "Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1 "
        "-ExpandProperty InstallLocation"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        timeout=5,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    location = proc.stdout.decode("utf8", errors="replace").strip()
    if not location or not Path(location).is_absolute():
        return b""
    archive = Path(location) / "app/resources/webview.asar"
    with archive.open("rb") as f:
        _, size, _, length = struct.unpack("<IIII", f.read(16))
        if length > 16_000_000 or length > size:
            return b""
        tree = json.loads(f.read(length))
        assets = tree["files"]["webview"]["files"]["assets"]["files"]
        for key, info in assets.items():
            if (
                key.startswith("codex-app-ga-logo.")
                and key.endswith(".png")
                and 0 < info["size"] <= MAX_BYTES
            ):
                f.seek(8 + size + int(info["offset"]))
                return f.read(info["size"])
    return b""


def icon(name: str) -> bytes:
    custom = os.getenv("WB_" + name.upper() + "_ICON")
    if custom:
        p = Path(custom)
    elif name == "workbuddy" and os.getenv("LOCALAPPDATA"):
        p = (
            Path(os.environ["LOCALAPPDATA"])
            / "Programs/WorkBuddy/Assets/Square44x44Logo.targetsize-256_altform-unplated.png"
        )
    elif name == "codex":
        return codex_icon()
    else:
        return b""
    if p.is_file() and p.stat().st_size <= MAX_BYTES:
        return p.read_bytes()
    return b""


@lru_cache(maxsize=2)
def avatar(name: str) -> str:
    if name not in ("codex", "workbuddy"):
        raise ValueError("Unknown participant")
    try:
        data = icon(name)
        if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) <= MAX_BYTES:
            value = base64.b64encode(data).decode("ascii")
            return f'<img class="wb-avatar" alt="" src="data:image/png;base64,{value}">'
    except (
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        OSError,
        struct.error,
        subprocess.SubprocessError,
    ):
        pass
    return f'<span class="wb-avatar wb-fallback" aria-hidden="true">{name[0].upper()}</span>'
